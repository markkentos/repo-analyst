from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select

from repomind.access import issue, once
from repomind.errors import Problem
from repomind.ingest.github import Project
from repomind.jobs import LostLease, Task, cancel, claim
from repomind.maintenance import delete_conversation
from repomind.runs import enqueue_run, execute_run
from repomind.runtime import Runtime
from repomind.store.schema import (
    Change,
    ClaimEvidence,
    ClaimRow,
    Conversation,
    Event,
    EvidenceRow,
    Guest,
    Job,
    Run,
    RunSource,
    now,
    uid,
)
from repomind.worker import Worker
from tests.conftest import seed


class Visibility:
    def project(self, name):
        return Project(123, name, "main")


@pytest.fixture
def ready(db):
    runtime = Runtime(db, github=Visibility)
    snap = seed(
        db,
        {
            "shop.py": "def total(items): return sum(items)\ndef checkout(items): return total(items)"
        },
    )
    with db.transaction(write=True) as session:
        owner = issue(session)[0].id
    runtime.authorize(owner, snap.id)
    return runtime, owner, snap.id


def start(runtime, owner, snapshot_id, question="Где находится total?", **kwargs):
    params = {"question": question, "snapshot_id": snapshot_id, **kwargs}
    return once(
        runtime.db,
        owner,
        "POST /runs",
        uid(),
        params,
        "run",
        lambda session: enqueue_run(session, runtime.settings, owner, uid(), **params),
    )


def count(session, table):
    return session.scalar(select(func.count()).select_from(table))


def test_atomic_answer_history_and_deletion(ready, db):
    runtime, owner, _ = ready
    request = start(*ready)
    worker = Worker(runtime)
    assert worker.step() and not worker.step()
    with db.transaction() as session:
        job = session.get(Job, request["run_id"])
        assert job.status == "succeeded" and job.result_id == job.id
        run = session.get(Run, job.id)
        assert run.answer["status"] == "answered" and run.effective_mode == "ask"
        assert count(session, ClaimRow) == len(run.answer["claims"])
        assert count(session, EvidenceRow) == len(run.answer["evidence"])
        assert count(session, ClaimEvidence) >= count(session, ClaimRow)
        events = list(session.scalars(select(Event).order_by(Event.seq)))
        assert [e.seq for e in events] == list(range(1, job.event_seq + 1))
        assert events[-1].type == "result" and events[-1].data["id"] == job.id
        assert run.versions["index"] and run.usage["tools"] > 0
    further = start(*ready, "Who calls it?", conversation_id=request["conversation_id"])
    assert worker.step()
    with db.transaction() as session:
        result = session.get(Run, further["run_id"])
        assert result.effective_mode == "impact" and result.selected_node_id == run.selected_node_id
        assert "checkout" in str(result.answer["claims"])
        assert result.audit["language"] == "en"
    with db.transaction(write=True) as session:
        delete_conversation(session, owner, request["conversation_id"])
    with db.transaction() as session:
        for table in (
            RunSource,
            ClaimEvidence,
            ClaimRow,
            EvidenceRow,
            Event,
            Job,
            Run,
            Conversation,
        ):
            assert not count(session, table)


def test_new_symbol_wins_over_a_pronoun_but_not_over_a_user_selection(ready, db):
    runtime, owner, snapshot = ready
    c = runtime.corpus(owner, snapshot)
    worker = Worker(runtime)
    dialog = None

    def ask(question, name, expected_mode, **kwargs):
        nonlocal dialog
        job = start(*ready, question, conversation_id=dialog, **kwargs)
        dialog = job["conversation_id"]
        assert worker.step()
        with db.transaction() as session:
            row = session.get(Run, job["run_id"])
            assert row.answer["status"] == "answered"
            assert c.node(row.selected_node_id).name == name
            assert row.effective_mode == expected_mode

    ask("Who calls total()?", "total", "impact")
    ask("А теперь где определена функция checkout?", "checkout", "ask")
    ask("Explain its return value.", "checkout", "ask")
    ask("What is the signature of total() and its return value?", "total", "ask")
    ask("Кто его вызывает?", "total", "impact")
    ask("Где она используется?", "total", "impact")
    ask(
        "Теперь покажи зависимость от total().",
        "checkout",
        "impact",
        mode="impact",
        selected_node_id=c.resolve("checkout")[0].id,
    )


def test_late_publication_and_failure_leave_no_answer(ready, db, monkeypatch):
    runtime, _, _ = ready
    request = start(*ready)
    lease = claim(db)

    class Canceller:
        def generate(self, payload, allowed, *, correction=None):
            with db.transaction(write=True) as session:
                cancel(session, session.get(Job, lease.id, with_for_update=True))
            return {"status": "insufficient_evidence", "claims": [], "limitations": ["missing"]}

    with pytest.raises(LostLease):
        execute_run(Task(db, lease), runtime, generator=Canceller())
    with db.transaction() as session:
        assert session.get(Job, request["run_id"]).status == "cancelled"
        assert not session.get(Run, request["run_id"]).answer
    import repomind.runs as runs

    original = runs._rows

    def crash(*args):
        original(*args)
        raise RuntimeError("private diagnostic")

    monkeypatch.setattr(runs, "_rows", crash)
    other = start(*ready)
    assert Worker(runtime).step()
    with db.transaction() as session:
        job = session.get(Job, other["run_id"])
        assert job.status == "failed" and job.error["code"] == "PROCESSING_ERROR"
        assert "private" not in str(job.error)
        assert not count(session, ClaimRow) and not count(session, EvidenceRow)
        assert not session.get(Run, other["run_id"]).answer
        assert not session.scalar(select(Event).where(Event.type == "result"))


def test_last_minute_timeout_preserves_consumed_usage_without_an_answer(ready, db, monkeypatch):
    runtime, _, _ = ready
    requested = start(*ready)

    def too_late(task, record, result, summary):
        assert task.usage is result.usage
        assert task.usage["tools"] > 0
        task.usage.update(generations=2, input_tokens=430, output_tokens=62)
        task.usage["calls"].append({"input": 430, "output": 62})
        monkeypatch.setattr(task, "remaining", lambda: 0.0)
        raise Problem("PROVIDER_UNAVAILABLE", "Late result", 503)

    monkeypatch.setattr("repomind.runs._publish", too_late)
    assert Worker(runtime).step()
    with db.transaction() as session:
        job = session.get(Job, requested["run_id"])
        run = session.get(Run, job.id)
        assert job.status == "failed" and job.error["code"] == "TIMEOUT"
        assert run.answer is None and not count(session, ClaimRow)
        assert run.usage == job.error["details"]["usage"]
        assert run.usage["generations"] == 2 and run.usage["input_tokens"] == 430
        assert len(run.usage["calls"]) == 1


def test_worker_checks_expiry_before_next_generation(ready, db):
    runtime, owner, _ = ready
    request = start(*ready)
    task = Task(db, claim(db))
    calls = []

    class Expiring:
        def generate(self, payload, allowed, *, correction=None):
            calls.append(correction)
            with db.transaction(write=True) as session:
                session.get(Guest, owner).expires_at = now() - timedelta(seconds=1)
            return {"status": "answered", "claims": [{"text": "invalid"}]}

    with pytest.raises(Problem, match="SESSION_EXPIRED") as failed:
        execute_run(task, runtime, generator=Expiring())
    task.fail(failed.value)
    with db.transaction() as session:
        assert session.get(Job, request["run_id"]).status == "failed"
        assert not session.get(Run, request["run_id"]).answer
        assert calls == [None]


def test_comparison_sources_and_settings(ready, db):
    runtime, owner, snap = ready
    previous = seed(db, {"shop.py": "def total(): return 0"}, "c" * 40)
    with pytest.raises(Problem, match="BASE_REQUIRED"):
        start(*ready, mode="compare")
    with pytest.raises(Problem, match="UNEXPECTED_BASE"):
        start(*ready, mode="plan", base_snapshot_id=previous.id)
    req = start(*ready, "Compare total", base_snapshot_id=previous.id)
    worker = Worker(runtime)
    assert worker.step()
    with db.transaction() as session:
        run = session.get(Run, req["run_id"])
        assert run.answer["comparison"]["total"] == 1 and count(session, Change) == 1
        assert count(session, RunSource) == 2
    with pytest.raises(Problem, match="CONVERSATION_MISMATCH"):
        start(runtime, owner, previous.id, conversation_id=req["conversation_id"])
    same = start(*ready, "Compare scopes", base_snapshot_id=snap)
    assert worker.step()
    with db.transaction() as session:
        assert session.get(Run, same["run_id"]).answer["comparison"]["identical"]
        assert count(session, RunSource) == 3


def test_expiration_without_waiting_for_lease_and_revocation(ready, db):
    runtime, owner, _ = ready
    request = start(*ready)
    lease = claim(db)
    with db.transaction(write=True) as session:
        job = session.get(Job, lease.id)
        job.deadline = now() - timedelta(seconds=1)
    assert claim(db) is None
    with db.transaction() as session:
        assert session.get(Job, request["run_id"]).error["code"] == "TIMEOUT"
    other = start(*ready)
    with db.transaction(write=True) as session:
        delete_conversation(session, owner, other["conversation_id"])
    assert not Worker(runtime).step()
    with db.transaction() as session:
        assert not session.get(Job, other["run_id"])
