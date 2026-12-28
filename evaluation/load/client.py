"""Black-box timing of the guest API. The only destinations are local test deployments."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from evaluation.load.metrics import USAGE, Data
from repomind.access import COOKIE

API = "/api/v1"


class Fault(Exception):
    """Only public error codes can reach the journal."""


def local(url: str) -> str:
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or not parsed.port
    ):
        raise ValueError("An explicit loopback origin with a port is required")
    return url


def code(data: Data) -> str:
    name = str((data.get("error") or {}).get("code") or "")
    return name if re.fullmatch(r"[A-Z][A-Z_0-9]{0,64}", name) else "SERVICE_ERROR"


def elapsed(start: float) -> float:
    return round(1000 * (time.perf_counter() - start), 3)


def decode(response: httpx.Response) -> Data:
    if not response.is_success:
        try:
            raise Fault(code(response.json()))
        except (ValueError, AttributeError):
            raise Fault(f"HTTP_{response.status_code}") from None
    data = response.json()
    if not isinstance(data, dict):
        raise Fault("INVALID_RESPONSE")
    return data


@asynccontextmanager
async def session(
    url: str, origin: str, generator: str
) -> AsyncIterator[tuple[httpx.AsyncClient, Data]]:
    async with httpx.AsyncClient(
        base_url=local(url) + API + "/",
        headers={"Origin": local(origin)},
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(30, connect=5),
    ) as client:
        info = decode(await client.get("session"))
        # httpx does not give loopback HTTP the secure-context exception that browsers use.
        # Set the cookie explicitly only inside this no-redirect, fixed-origin client.
        client.headers.update(
            {"Cookie": f"{COOKIE}={client.cookies[COOKIE]}", "X-CSRF-Token": info["csrf_token"]}
        )
        try:
            if (
                generator not in {"local", "extractive", "disabled"}
                or info["capabilities"]["generator"] != generator
                or info["capabilities"]["external_generation"]
            ):
                raise ValueError("Unexpected generator mode. No operations started")
            yield client, info
        finally:
            decode(await client.delete("session"))


async def events(client: httpx.AsyncClient, path: str, row: Data, start: float) -> None:
    async with client.stream("GET", path + "/events") as response:
        if not response.is_success:
            await response.aread()
            decode(response)
        if not response.headers.get("content-type", "").startswith("text/event-stream"):
            raise Fault("INVALID_STREAM")
        cursor = 0
        frame: dict[str, str] = {}
        async for line in response.aiter_lines():
            if line.startswith(":"):
                continue
            if line:
                key, _, content = line.partition(":")
                frame[key] = content.lstrip()
                continue
            if not frame:
                continue
            if frame.get("id") != str(cursor + 1):
                raise Fault("JOURNAL_GAP")
            cursor += 1
            event = frame.get("event")
            payload = json.loads(frame["data"])
            if cursor == 1:
                if event != "state" or payload.get("status") != "queued":
                    raise Fault("MISSING_FIRST_STATE")
                row["first_ms"] = elapsed(start)
            if event in {"result", "failed", "cancelled"}:
                row.update(elapsed_ms=elapsed(start), events=cursor, terminal=event)
                return
            frame.clear()
        raise Fault("INCOMPLETE_STREAM")


def _interval(obj: Data, field: str) -> float:
    return round(
        1000
        * (
            datetime.fromisoformat(obj[field]) - datetime.fromisoformat(obj["created_at"])
        ).total_seconds(),
        3,
    )


async def operation(client: httpx.AsyncClient, row: Data, body: Data, start: float) -> Data:
    cold = row["kind"] == "cold"
    key = "job_id" if cold else "run_id"
    result = decode(
        await client.post(
            "imports" if cold else "runs", headers={"Idempotency-Key": uuid4().hex}, json=body
        )
    )
    path = ("jobs/" if cold else "runs/") + result[key]
    await events(client, path, row, start)
    then = time.perf_counter()
    obj = decode(await client.get(path))
    row["result_read_ms"] = elapsed(then)
    if obj[key] != result[key]:
        raise Fault("WRONG_RESULT")
    if obj.get("started_at"):
        row["queue_ms"] = _interval(obj, "started_at")
    if obj.get("ended_at"):
        row["server_ms"] = _interval(obj, "ended_at")
    row["status"] = obj["status"]
    if not cold:
        if (obj["snapshot_id"], obj["question"], obj["base_snapshot_id"]) != (
            body["snapshot_id"],
            body["question"],
            body.get("base_snapshot_id"),
        ):
            raise Fault("MIXED_RUN")
        usage = obj["usage"]
        row["usage"] = {k: int(usage[k]) for k in USAGE if k in usage}
        row["unreported_calls"] = max(0, usage["generations"] - len(usage["calls"]))
        row["mode"] = obj.get("effective_mode")
        if obj.get("answer"):
            row["answer_status"] = obj["answer"]["status"]
            row["generation"] = obj["answer"]["generation"]
    if obj["status"] not in {"completed", "succeeded"}:
        error = obj.get("error") or {}
        stage = str(error.get("stage", ""))
        if re.fullmatch(r"[a-z_]{1,32}", stage):
            row["failed_stage"] = stage
        delay = error.get("retry_after")
        if isinstance(delay, int) and delay > 0:
            row["retry_after"] = delay
        raise Fault(code(obj))
    if row["terminal"] != "result" or (not cold and not obj.get("answer")):
        raise Fault("MISSING_RESULT")
    return obj


@asynccontextmanager
async def timed(row: Data) -> AsyncIterator[float]:
    start = time.perf_counter()
    try:
        async with asyncio.timeout(665 if row["kind"] == "cold" else 125):
            yield start
    except Fault as problem:
        row["error"] = str(problem)
    except (TimeoutError, httpx.TimeoutException):
        row["error"] = "CLIENT_TIMEOUT"
    except httpx.HTTPError:
        row["error"] = "CONNECTION_ERROR"
    except (KeyError, ValueError, AttributeError, TypeError):
        row["error"] = "INVALID_RESPONSE"
    finally:
        row.setdefault("elapsed_ms", elapsed(start))
