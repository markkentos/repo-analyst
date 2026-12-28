from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack
from threading import Barrier, get_ident
from time import perf_counter

import httpx
import pytest

from evaluation.load.archive import Archive, ArchiveRuntime
from evaluation.load.client import Fault, events, local, session
from evaluation.load.cold import next_delay, sample
from evaluation.load.cold import run as run_cold
from evaluation.load.metrics import Journal, distribution, report, summarize
from evaluation.load.ready import Pace, open_guest, step
from evaluation.load.stand import fresh, serve
from repomind.config import EXAMPLES
from repomind.errors import Problem
from repomind.runs import execute_run
from tests.fakes import archive


def test_archive_replay_is_pinned_and_counts_only_local_reads(tmp_path, monkeypatch):
    example = EXAMPLES[0]
    path = tmp_path / f"{example.sha}.tar.gz"
    files = [("r/src/a.py", b"def add(x, y): return x + y"), ("r/" + example.license_path, b"BSD")]
    path.write_bytes(archive(files))
    with pytest.raises(Problem, match="INDEX_INTEGRITY_ERROR"):
        Archive.load(tmp_path, example)
    path.write_bytes(archive(files[:1], example.sha))
    with pytest.raises(ValueError, match="Incomplete"):
        Archive.load(tmp_path, example)
    path.write_bytes(archive(files, example.sha))
    data = Archive.load(tmp_path, example)
    assert len(data.metadata["sha256"]) == 64 and data.metadata["bytes"] == path.stat().st_size
    with pytest.raises(ValueError, match="outside"):
        data.replay(httpx.Request("GET", "https://api.github.com/repos/a/b"))
    monkeypatch.setattr("repomind.ingest.github.public_address", lambda host: pytest.fail(host))
    with fresh(False, "features") as db:
        db.settings.poll_seconds = 0.04
        row = asyncio.run(sample(ArchiveRuntime(db, data), example, 0))
    assert row["status"] == "ready" and row["files"] == 1
    assert row["local_reads"] == 4 and "transfers" not in row
    assert row["external_ms"] == row["github_requests"] == row["reused"] == 0
    assert row["elapsed_ms"] >= row["replay_ms"] >= 0


def test_independent_cold_runs_in_fresh_processes(tmp_path):
    example = EXAMPLES[0]
    files = [("r/src/a.py", b"def add(x, y): return x + y"), ("r/" + example.license_path, b"BSD")]
    data = Archive(example, archive(files, example.sha))
    journal = Journal(tmp_path / "out", {"groups": ["cold"], "path": "archive", "planned": 2})
    asyncio.run(run_cold(journal, example, 2, False, "features", 0.0, data))
    journal.finish()
    result = report(journal.folder)
    assert result["samples"] == 2 and result["failures"] == 0
    assert result["groups"]["cold"]["completed"] == 2 and not result["interrupted"]
    for i, line in enumerate((journal.folder / "samples.jsonl").read_bytes().splitlines()):
        row = json.loads(line)
        assert row["index"] == i and row["reused"] == 0 and row["local_reads"] == 4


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


def test_five_workers_process_distinct_guests_on_one_snapshot(site, monkeypatch):
    rendezvous = Barrier(5, timeout=20)
    identities = []
    site.runtime.settings.poll_seconds = 0.05
    origin = site.runtime.settings.origin

    def together(task, runtime):
        identities.append((get_ident(), task.lease.id, task.lease.session_id, id(runtime)))
        rendezvous.wait()
        return execute_run(task, runtime)

    monkeypatch.setattr("repomind.worker.execute_run", together)

    async def concurrent(url):
        pace = Pace()
        async with AsyncExitStack() as stack:
            guests = [await open_guest(stack, url, origin, "extractive", pace) for _ in range(5)]
            rows = await asyncio.gather(
                *(step(g, "direct", i, i, 1, pace) for i, g in enumerate(guests))
            )
            assert all("error" not in row and row["terminal"] == "result" for row in rows), rows
            assert len({row["question"] for row in rows}) == 5

    with serve(site.runtime, ("run",), workers=5) as url:
        asyncio.run(concurrent(url))
    assert len(identities) == 5
    assert [len(set(col)) for col in zip(*identities, strict=True)] == [5, 5, 5, 1]
