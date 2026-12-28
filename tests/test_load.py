from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack
from time import perf_counter

import httpx
import pytest

from evaluation.load.client import Fault, events, local, session
from evaluation.load.cold import next_delay
from evaluation.load.metrics import Journal, distribution, report, summarize
from evaluation.load.ready import Pace, open_guest, step
from evaluation.load.stand import serve


def test_live_imports_stop_on_outages_and_never_repeat_an_individual_failure():
    timeout = {"error": "GITHUB_UNAVAILABLE", "transfers": [{"code": "CONNECT_TIMEOUT"}]}
    assert next_delay({}, 10, True) == 10
    assert next_delay({}, -10, False) == 0
    assert next_delay(timeout, 10, False) == 120
    assert next_delay(timeout, 200, False) == 200
    assert next_delay(timeout, 10, True) is None
    assert next_delay({**timeout, "retry_after": 15}, 10, False) is None
    assert next_delay({**timeout, "transfers": [{"http_status": 429}]}, 10, False) is None
    assert next_delay({"error": "REPOSITORY_UNAVAILABLE"}, 30, False) is None
    assert next_delay({"error": "OUT_OF_PROFILE"}, 30, False) is None


def test_percentiles_failures_and_minimum_counts(tmp_path):
    assert distribution([])["p95_ms"] is None
    assert distribution([20, *range(1, 20)])["p95_ms"] == 19
    assert distribution([21, *range(1, 21)])["p95_ms"] == 20
    rows = [{"kind": "direct", "elapsed_ms": 300, "first_ms": 20} for _ in range(100)]
    rows[-1] = {"kind": "direct", "elapsed_ms": 60000, "error": "TIMEOUT"}
    result = summarize(rows, ("direct",))
    assert result["samples"] == 100
    assert result["technical_fraction"] == 0.01
    assert result["first"]["missing"] == 1
    assert result["first"]["passed"] is False
    assert result["groups"]["direct"]["passed"] is None
    assert result["groups"]["direct"]["failed"]["p95_ms"] == 60000
    rows[-2] = rows[-1]
    assert not summarize(rows, ("direct",))["below_two_percent"]
    path = tmp_path / "load"
    journal = Journal(path, {"path": "local", "planned": 100, "groups": ["direct"]})
    journal.save(rows[0])
    journal.finish()
    data = json.loads((path / "report.json").read_bytes())
    assert (
        data["interrupted"]
        and data["technical_fraction"] == 0
        and data["below_two_percent"] is None
    )
    assert report(path) == data
    (path / "samples.jsonl").write_text('{"seq":2,"kind":"direct"}\n')
    with pytest.raises(ValueError):
        report(path)


@pytest.mark.parametrize(
    "value",
    [
        "https://example.com:8080",
        "http://localhost:9000/path",
        "http://localhost:9000?secret=yes",
        "http://127.0.0.1:8000@elsewhere:8080",
        "http://name@127.0.0.1:80",
        "file:///tmp",
        "http://localhost",
    ],
)
def test_load_client_stays_local(value):
    with pytest.raises(ValueError):
        local(value)


def test_timing_does_not_accept_a_truncated_event_stream():
    async def run():
        message = b'id: 1\nevent: state\ndata: {"status":"queued"}\n\n: keep-alive\n\n'
        async with httpx.AsyncClient(
            base_url="http://localhost:1",
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200, headers={"content-type": "text/event-stream"}, content=message
                )
            ),
        ) as client:
            row = {}
            with pytest.raises(Fault, match="INCOMPLETE_STREAM"):
                await events(client, "runs/id", row, perf_counter())
            assert row["first_ms"] >= 0 and "elapsed_ms" not in row

    asyncio.run(run())


def test_measure_through_socket_including_queue_and_terminal_event(site):
    site.runtime.settings.poll_seconds = 0.04
    origin = site.runtime.settings.origin

    async def run(url):
        pace = Pace()
        async with AsyncExitStack() as stack:
            guest = await open_guest(stack, url, origin, "extractive", pace)
            row = await step(guest, "direct", 0, 0, 1, pace)
            assert "error" not in row
            assert row["requested_mode"] == "ask" and row["events"] >= 2
            assert row["elapsed_ms"] >= row["first_ms"] >= 0
            assert row["server_ms"] >= row["queue_ms"] >= 0
            assert "csrf" not in str(row) and site.snap not in str(row)
            assert not row["usage"]["microdollars"]
            assert (await step(guest, "read", 0, 0, 1, pace))["error"] == "NOT_FOUND"
        with pytest.raises(ValueError, match="Unexpected generator"):
            async with session(url, origin, "local"):
                pytest.fail("Skipped mode check")

    with serve(site.runtime, ("run",)) as url:
        asyncio.run(run(url))
