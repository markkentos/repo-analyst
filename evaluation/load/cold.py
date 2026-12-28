"""Pin one approved SHA and time each live import in an entirely new store."""

from __future__ import annotations

import asyncio
import time
from typing import Literal

from evaluation.load.client import Fault, decode, operation, session, timed
from evaluation.load.metrics import Data, Journal
from evaluation.load.stand import fresh, serve
from repomind.config import Example
from repomind.runtime import Runtime


async def sample(runtime: Runtime, example: Example, index: int) -> Data:
    row: Data = {"index": index, "kind": "cold"}
    body = {"url": "https://github.com/" + example.repo, "ref": example.sha, "scope": "src"}
    if not runtime.encoder:
        raise ValueError("Required encoder was not loaded")
    with serve(runtime) as url:
        async with (
            session(url, runtime.settings.origin, "disabled") as (client, _),
            timed(row) as start,
        ):
            obj = await operation(client, row, body, start)
            source = decode(await client.get("snapshots/" + obj["snapshot_id"]))
            if (
                source["scope"] != "src"
                or source["sha"] != example.sha
                or source["repo"] != example.repo
            ):
                raise Fault("INCORRECT_REVISION")
            stages = source["stages"]
            row.update(
                files=source["admitted"],
                tokens=source["tokens"],
                chunks=source["chunks"],
                status=source["status"],
                index_version=source["index_version"],
                external_ms=sum(stages[k]["duration_ms"] for k in ("resolve", "acquire")),
                github_requests=sum(stages[k]["requests"] for k in ("resolve", "acquire")),
                stages_ms={
                    stage: v["duration_ms"] for stage, v in stages.items() if "duration_ms" in v
                },
                vectors=stages["embed"]["vectors"],
                reused=stages["embed"]["reused"],
            )
            if row["reused"] or not row["vectors"] or row["status"] != "ready":
                raise Fault("INCOMPLETE_COLD_BUILD")
            if row["files"] > 300 or row["tokens"] > 100_000:
                raise Fault("OUT_OF_PROFILE")
    return row


async def run(
    folder: Journal,
    example: Example,
    count: int,
    postgres: bool,
    encoder: Literal["features", "qwen"],
    interval: float,
) -> None:
    for i in range(count):
        before = time.monotonic()
        with fresh(postgres, encoder) as db:
            row = await sample(Runtime(db), example, i)
            folder.save(row)
        if row.get("error") in {"GITHUB_UNAVAILABLE", "REPOSITORY_UNAVAILABLE", "OUT_OF_PROFILE"}:
            # Avoid producing repeated traffic to an unavailable public source.
            break
        if i + 1 < count:
            await asyncio.sleep(max(0.0, interval - (time.monotonic() - before)))
