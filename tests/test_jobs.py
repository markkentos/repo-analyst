from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from sqlalchemy import select

from repomind.errors import Problem
from repomind.ingest.content import Entry
from repomind.ingest.github import Project, Revision
from repomind.ingest.service import build_import, resolve_import
from repomind.jobs import LostLease, Task, cancel, claim, enqueue, finish, owned
from repomind.store.blobs import storage
from repomind.store.schema import Access, Event, Guest, Job, Snapshot, now, uid
from tests.fakes import SHA


class Source:
    requests = 0
    current = SHA

    def __init__(self):
        self.received = []

    def resolve(self, url, ref):
        return Revision(Project(42, "demo/repo", "main"), self.current)

    def acquire(self, rev, scope):
        self.received.append(rev.sha)
        return iter([Entry("foo.py", "file", 4, lambda: b"pass")]), True


def queue(db, kind="import"):
    with db.transaction(write=True) as session:
        guest = Guest(id=uid(), expires_at=now() + timedelta(days=1))
        session.add(guest)
        session.flush()
        return enqueue(
            session,
            kind=kind,
            owner=guest.id,
            request_id=uid(),
            deadline=now() + timedelta(minutes=10),
            payload={"url": "https://github.com/demo/repo"},
        )


def expire(db, lease):
    with db.transaction(write=True) as session:
        job = session.get(Job, lease.id)
        job.lease_until = now() - timedelta(seconds=1)


def test_one_live_lease_and_recovery(db):
    job = queue(db)
    with ThreadPoolExecutor(max_workers=2) as pool:
        leases = list(pool.map(lambda _: claim(db), range(2)))
    assert leases.count(None) == 1
    first = next(lease for lease in leases if lease)
    assert first.id == job.id and first.generation == 1
    expire(db, first)
    second = claim(db)
    assert second.id == first.id and second.generation == 2
    with pytest.raises(LostLease), db.transaction(write=True) as session:
        finish(session, owned(session, first), "succeeded")
    with db.transaction(write=True) as session:
        finish(session, owned(session, second), "succeeded", result_id="done")
    with db.transaction() as session:
        completed = session.get(Job, job.id)
        assert completed.result_id == "done"
        events = session.scalars(
            select(Event).where(Event.job_id == job.id).order_by(Event.seq)
        ).all()
        assert [e.type for e in events] == ["state", "state", "state", "result"]
        with pytest.raises(Problem, match="ALREADY_FINISHED"):
            cancel(session, completed)


def test_three_attempts_do_not_leave_the_queue_blocked(db):
    job = queue(db)
    for _ in range(3):
        lease = claim(db)
        Task(db, lease).progress("resolve", {"complete": True})
        expire(db, lease)
    assert claim(db) is None
    with db.transaction() as session:
        failed = session.get(Job, job.id)
        assert failed.status == "failed" and failed.error["details"]["last_stage"] == "resolve"
        assert failed.error["code"] == "WORKER_LOST"


def test_shared_import_cancel_one_restart_and_publish_original_sha(db):
    source = Source()
    first = queue(db)
    second = queue(db)
    for _ in range(2):
        lease = claim(db, ("import",))
        resolve_import(Task(db, lease), source)
    source.current = "b" * 40
    with db.transaction(write=True) as session:
        j1 = session.get(Job, first.id)
        j2 = session.get(Job, second.id)
        assert j1.snapshot_id == j2.snapshot_id and j1.waiting_for == j2.waiting_for
        assert session.get(Snapshot, j1.snapshot_id).status == "building"
        assert cancel(session, j1) == 202
        assert cancel(session, j1) == 200
    stale = claim(db)
    assert stale.kind == "build"
    expire(db, stale)
    task = Task(db, claim(db))
    with task.heartbeat():
        build_import(task, source, storage(db.settings))
    with pytest.raises(LostLease):
        Task(db, stale).progress("publish")
    assert source.received == [SHA]
    with db.transaction() as session:
        j1 = session.get(Job, first.id)
        j2 = session.get(Job, second.id)
        assert j1.status == "cancelled" and j2.status == "succeeded"
        assert session.get(Access, (first.session_id, j1.snapshot_id)) is None
        assert session.get(Access, (second.session_id, j2.snapshot_id))
        assert session.get(Snapshot, j2.snapshot_id).sha == SHA
        received = list(
            session.scalars(select(Event).where(Event.job_id == j2.id).order_by(Event.seq))
        )
        assert [e.seq for e in received] == list(range(1, len(received) + 1))
        assert received[-1].type == "result"
        assert {e.data.get("stage") for e in received} >= {
            "resolve",
            "acquire",
            "filter",
            "parse",
            "link",
            "chunk",
            "embed",
            "validate",
            "publish",
        }
    source.current = SHA
    another = queue(db)
    resolve_import(Task(db, claim(db)), source)
    with db.transaction() as session:
        replay = session.get(Job, another.id)
        assert replay.status == "succeeded" and replay.result_id == j2.snapshot_id
        assert replay.counters["reused_snapshot"]


def test_last_subscriber_cancelled_no_build(db):
    job = queue(db)
    resolve_import(Task(db, claim(db)), Source())
    with db.transaction(write=True) as session:
        waiting = session.get(Job, job.id)
        cancel(session, waiting)
    assert claim(db) is None
    with db.transaction() as session:
        assert session.get(Snapshot, waiting.snapshot_id).status == "failed"
