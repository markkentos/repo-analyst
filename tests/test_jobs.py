from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event as Signal

import pytest
from sqlalchemy import func, select

from repomind.errors import Problem
from repomind.ingest.content import Entry
from repomind.ingest.github import Project, Revision
from repomind.ingest.service import build_import, github_for_task, resolve_import
from repomind.jobs import LostLease, Task, cancel, claim, enqueue, finish, owned
from repomind.search.encoders import FeatureEncoder
from repomind.store.blobs import storage
from repomind.store.schema import Access, Event, Guest, Job, Snapshot, SourceFile, now, uid
from tests.fakes import SHA
from tests.test_upstream import REV, tree_reader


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


def test_lazy_subtree_reads_are_reported_and_capped_across_leases(db):
    class Resolve:
        requests = 2

        def resolve(self, url, ref):
            return REV

    job = queue(db)
    with db.transaction(write=True) as session:
        row = session.get(Job, job.id)
        row.payload = {**row.payload, "scope": "lib/src"}
    resolve_import(Task(db, claim(db)), Resolve())
    first = claim(db, ("build",))
    Task(db, first).reserve_github_read()
    expire(db, first)
    with pytest.raises(LostLease):
        Task(db, first).reserve_github_read()
    # 2 resolution reads, one before lease loss, two for the initial archive
    # and five to traverse the subtree and read one eligible file.
    db.settings.limits = db.settings.limits.model_copy(update={"github_requests": 10})
    task = Task(db, claim(db, ("build",)))
    client = tree_reader()
    client.check = task.reserve_github_read
    build_import(task, client, storage(db.settings))
    with db.transaction() as session:
        snap = session.get(Snapshot, session.get(Job, job.id).snapshot_id)
        stages = snap.manifest["stages"]
        assert snap.status == "partial"
        assert stages["resolve"]["requests"] == 2
        assert stages["acquire"]["requests"] == 2
        assert stages["acquire"]["previous_requests"] == 1
        assert stages["filter"]["requests"] == 5
        assert 0 <= stages["filter"]["transfer_ms"] <= stages["filter"]["duration_ms"] + 1
        assert session.get(Job, task.lease.id).payload["github_requests"] == 8
        done = list(session.scalars(select(Event).where(Event.job_id == job.id)))
        assert any(e.data.get("stage") == "filter" and e.data.get("requests") == 5 for e in done)


def test_exhausted_source_budget_prevents_the_next_attempt_after_recovery(db):
    db.settings.limits = db.settings.limits.model_copy(update={"github_requests": 2})
    job = queue(db)
    first = claim(db)
    Task(db, first).reserve_github_read()
    expire(db, first)
    task = Task(db, claim(db))
    reader = github_for_task(db.settings, task)
    reader.transport = tree_reader().transport
    with pytest.raises(Problem, match="IMPORT_LIMIT_EXCEEDED") as err:
        reader.acquire(REV, "lib/src")
    assert err.value.details == {"limit": "github_requests"}
    assert reader.requests == 1
    with db.transaction() as session:
        assert session.get(Job, job.id).payload["github_requests"] == 2
        assert not session.scalar(select(func.count()).select_from(Snapshot))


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


def test_lease_takeover_during_embedding_has_one_commit_point(db):
    source = Source()
    request = queue(db)
    resolve_import(Task(db, claim(db)), source)
    stale = claim(db, ("build",))
    entering, resume = Signal(), Signal()

    class Paused(FeatureEncoder):
        def encode(self, *args, **kwargs):
            entering.set()
            if not resume.wait(40):
                raise TimeoutError
            return super().encode(*args, **kwargs)

    store = storage(db.settings)
    with ThreadPoolExecutor(max_workers=1) as pool:
        # Stop progress and heartbeats while the old worker is outside the database.
        original = pool.submit(build_import, Task(db, stale), source, store, Paused())
        try:
            assert entering.wait(20)
            with db.transaction() as session:
                assert session.get(Job, stale.id).stage == "embed"
                assert session.get(Snapshot, stale.snapshot_id).status == "building"
                assert session.scalar(select(func.count()).select_from(SourceFile)) == 0
                assert session.scalar(select(Access)) is None
            expire(db, stale)
            current = claim(db, ("build",))
            assert current.id == stale.id and current.generation == 2
            build_import(Task(db, current), source, store)
        finally:
            resume.set()
        with pytest.raises(LostLease):
            original.result(timeout=10)
    assert source.received == [SHA, SHA]
    with db.transaction() as session:
        assert session.get(Job, request.id).result_id == stale.snapshot_id
        assert session.get(Snapshot, stale.snapshot_id).status == "ready"
        assert session.scalar(select(func.count()).select_from(SourceFile)) == 1
        assert session.scalar(select(func.count()).select_from(Access)) == 1
        for job in (request.id, stale.id):
            terminal = list(
                session.scalars(
                    select(Event.type).where(
                        Event.job_id == job, Event.type.in_(("result", "failed", "cancelled"))
                    )
                )
            )
            assert terminal == ["result"]
