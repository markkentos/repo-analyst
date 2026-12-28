"""Pin one approved SHA and time each import in an entirely new store."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager
from multiprocessing import get_context
from typing import Literal

from evaluation.load.archive import Archive, ArchiveRuntime
from evaluation.load.client import Fault, decode, operation, session, timed
from evaluation.load.metrics import Data, Journal
from evaluation.load.stand import fresh, serve
from repomind.config import Example, Settings
from repomind.ingest.github import log as github_log
from repomind.runtime import Runtime
from repomind.store.db import Database
from repomind.telemetry import SafeFormatter


class _Attempts(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.setFormatter(SafeFormatter())
        self.rows: list[Data] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.msg == "github.read":
            data = json.loads(self.format(record))
            fields = ("stage", "attempt", "http_status", "duration_ms", "retry_after", "code")
            self.rows.append({key: data[key] for key in fields if key in data})


@contextmanager
def attempts() -> Iterator[list[Data]]:
    """Observe this single-tenant stand, including attempts that fail before headers arrive."""
    level = github_log.level
    handler = _Attempts()
    github_log.addHandler(handler)
    github_log.setLevel(logging.INFO)
    try:
        yield handler.rows
    finally:
        github_log.setLevel(level)
        github_log.removeHandler(handler)
        handler.close()


async def sample(runtime: Runtime, example: Example, index: int) -> Data:
    row: Data = {"index": index, "kind": "cold"}
    body = {"url": "https://github.com/" + example.repo, "ref": example.sha, "scope": "src"}
    if not runtime.encoder:
        raise ValueError("Required encoder was not loaded")
    with attempts() as transfers, serve(runtime) as url:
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
                external_ms=sum(stages[k]["duration_ms"] for k in ("resolve", "acquire"))
                + stages["filter"].get("transfer_ms", 0),
                github_requests=sum(
                    stages[k].get("requests", 0) for k in ("resolve", "acquire", "filter")
                )
                + stages["acquire"].get("previous_requests", 0),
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
    ms = round(sum(item["duration_ms"] for item in transfers), 3)
    if isinstance(runtime, ArchiveRuntime):
        row.update(local_reads=len(transfers), replay_ms=ms, external_ms=0, github_requests=0)
    else:
        row.update(transfers=transfers, transfer_ms=ms)
    return row


def next_delay(row: Data, wait: float, previous_failure: bool) -> float | None:
    """Keep isolated transport failures in the sample. Stop on rate limits or an outage."""
    code = row.get("error")
    if not code:
        return max(0.0, wait)
    if code != "GITHUB_UNAVAILABLE" or previous_failure or row.get("retry_after"):
        return None
    transfers = row.get("transfers", [])
    if not transfers or transfers[-1].get("code") not in {
        "CONNECT_FAILURE",
        "CONNECT_TIMEOUT",
        "READ_TIMEOUT",
        "NETWORK_FAILURE",
        "NETWORK_TIMEOUT",
        "DNS_FAILURE",
    }:
        return None
    # This schedules the next independent import. There is no retry of a measured job.
    return max(120.0, wait)


def _measure(settings: Settings, example: Example, index: int, archive: Archive | None) -> Data:
    db = Database(settings)
    try:
        runtime = ArchiveRuntime(db, archive) if archive else Runtime(db)
        return asyncio.run(sample(runtime, example, index))
    finally:
        db.close()


async def isolated(
    settings: Settings, example: Example, index: int, archive: Archive | None
) -> Data:
    """Release every native model allocation before opening the next independent stand.

    The supervisor owns the schema and temp directory. The child receives settings over
    process IPC, builds its own connections, serves one request, and exits before cleanup.
    """
    before = time.monotonic()
    try:
        with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as worker:
            return await asyncio.get_running_loop().run_in_executor(
                worker, _measure, settings, example, index, archive
            )
    except BrokenProcessPool:
        # A dead process cannot supply either a publication time or a terminal event.
        return {
            "index": index,
            "kind": "cold",
            "error": "STAND_EXITED",
            "elapsed_ms": None,
            "stand_ms": round((time.monotonic() - before) * 1000, 3),
        }


async def run(
    folder: Journal,
    example: Example,
    count: int,
    postgres: bool,
    encoder: Literal["features", "qwen"],
    interval: float,
    archive: Archive | None = None,
) -> None:
    previous_failure = False
    for i in range(count):
        before = time.monotonic()
        with fresh(postgres, encoder) as db:
            row = await isolated(db.settings, example, i, archive)
            folder.save(row)
        delay = next_delay(row, interval - (time.monotonic() - before), previous_failure)
        if delay is None:
            break
        previous_failure = bool(row.get("error"))
        if i + 1 < count:
            await asyncio.sleep(delay)
