from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from repomind.access import AccessGate, csrf, digest, guest, issue, once, revoke
from repomind.billing import cost, microdollars, reserve, settle
from repomind.errors import Problem
from repomind.ingest.github import Project, github_error, unavailable
from repomind.jobs import claim, enqueue
from repomind.maintenance import cleanup, detach
from repomind.store.blobs import storage
from repomind.store.schema import (
    Access,
    Guest,
    Job,
    Repository,
    Snapshot,
    Spend,
    now,
    uid,
)
from tests.conftest import seed


class GitHubVisibility:
    status = "open"
    checks = 0

    def project(self, name):
        self.checks += 1
        if self.status == "gone":
            raise unavailable()
        if self.status == "offline":
            raise github_error(45)
        return Project(123, name, "main")


def test_sessions_and_public_revocation(db):
    snapshot = seed(db, {"x.md": "hello"})
    with db.transaction(write=True) as session:
        a, token = issue(session)
        b, _ = issue(session)
    assert a.id == digest(token) and token != a.id and csrf(token) != a.id
    github = GitHubVisibility()
    gate = AccessGate(db, lambda: github)
    assert gate.open(a.id, snapshot.id)[0].id == snapshot.id
    gate.open(a.id, snapshot.id)
    assert github.checks == 1
    gate.open(b.id, snapshot.id)
    assert github.checks == 2
    with db.transaction(write=True) as session:
        session.get(Repository, snapshot.repo_id).checked_at = now() - timedelta(minutes=16)
    github.status = "offline"
    with pytest.raises(Problem, match="GITHUB_UNAVAILABLE") as refused:
        gate.open(a.id, snapshot.id)
    assert refused.value.details == {"access": "unverified"}
    assert refused.value.retry_after == 45
    github.status = "gone"
    with pytest.raises(Problem, match="NOT_FOUND"):
        gate.open(a.id, snapshot.id)
    assert not gate.available(b.id)
    with pytest.raises(Problem, match="NOT_FOUND"):
        gate.open(b.id, snapshot.id)
    assert cleanup(db, storage(db.settings)) == {"snapshots": 1, "objects": 1}


def test_listing_rechecks_owner_after_waiting_for_repository_visibility(db):
    snapshot = seed(db, {"a.md": "hello"})
    with db.transaction(write=True) as session:
        owner, _ = issue(session)
        session.get(Repository, snapshot.repo_id).checked_at = now() - timedelta(minutes=16)

    class Delayed(GitHubVisibility):
        def project(self, name):
            with db.transaction(write=True) as session:
                revoke(session, guest(session, owner.id, lock=True))
            return super().project(name)

    with pytest.raises(Problem, match="SESSION_EXPIRED"):
        AccessGate(db, Delayed).available(owner.id, pinned_only=True)


def test_detach_and_sweep_preserve_shared_blobs(db):
    a = seed(db, {"a.md": "hello", "other.md": "other"}, pinned=False)
    b = seed(db, {"b.md": "hello"}, sha="b" * 40)
    with db.transaction(write=True) as session:
        first, _ = issue(session)
        second, _ = issue(session)
        for owner in (first.id, second.id):
            session.add(Access(session_id=owner, snapshot_id=a.id, imported=True))
    with db.transaction(write=True) as session:
        detach(session, first.id, a.id)
    gate = AccessGate(db)
    with pytest.raises(Problem, match="NOT_FOUND"):
        gate.open(first.id, a.id)
    assert gate.open(second.id, a.id)
    with db.transaction(write=True) as session:
        detach(session, second.id, a.id)
    store = storage(db.settings)
    assert cleanup(db, store) == {"snapshots": 1, "objects": 1}
    with db.transaction() as session:
        assert session.get(Snapshot, b.id)
    assert store.get(digest("hello")) == b"hello"
    assert cleanup(db, store) == {"snapshots": 0, "objects": 0}


def test_24_hour_expiry_and_explicit_revoke(db):
    with db.transaction(write=True) as session:
        old, _ = issue(session)
        user, _ = issue(session)
        old.expires_at = now() - timedelta(seconds=1)
        old.last_used_at = now() - timedelta(hours=25)
        job = enqueue(
            session,
            kind="run",
            request_id=uid(),
            owner=user.id,
            deadline=now() + timedelta(minutes=1),
        )
        revoke(session, user)
        assert session.get(Job, job.id).status == "cancelled"
    with db.transaction() as session:
        for x in (old, user):
            with pytest.raises(Problem, match="SESSION_EXPIRED"):
                guest(session, x.id)
    cleanup(db, storage(db.settings))
    with db.transaction() as session:
        assert not session.scalar(select(Guest))
        assert not session.scalar(select(Job))


def test_parallel_idempotency_and_limit(db):
    with db.transaction(write=True) as session:
        user, _ = issue(session)

    def send(key="same", body=None):
        def create(session):
            j = enqueue(
                session,
                kind="import",
                request_id=uid(),
                owner=user.id,
                deadline=now() + timedelta(seconds=30),
            )
            return {"job_id": j.id}

        return once(db, user.id, "POST /imports", key, body or {"x": 1}, "import", create)

    with ThreadPoolExecutor(max_workers=3) as pool:
        ids = [record["job_id"] for record in pool.map(lambda _: send(), range(3))]
    assert len(set(ids)) == 1
    with pytest.raises(Problem, match="IDEMPOTENCY_CONFLICT"):
        send(body={"x": 2})
    with pytest.raises(Problem, match="OPERATION_ACTIVE"):
        send("other")
    with db.transaction(write=True) as session:
        owner = guest(session, user.id)
        assert owner.imports == 1
        owner.imports = 3
    with pytest.raises(Problem, match="QUOTA_EXHAUSTED"):
        send("other")
    assert send()["job_id"] == ids[0]


def test_decimal_budgets_are_truncated_only_below_one_microdollar():
    assert microdollars(0.000249) == 249
    assert microdollars(0.00024999) == 249
    assert microdollars(0.00000099) == 0


def test_atomic_limits_and_unknown_charge(db):
    for _ in range(2):
        with db.transaction(write=True) as session:
            user, _ = issue(session)
            enqueue(
                session,
                kind="run",
                request_id=uid(),
                owner=user.id,
                deadline=now() + timedelta(minutes=1),
            )
    leases = [claim(db), claim(db)]
    with pytest.raises(Problem, match="PAYMENTS_DISABLED"):
        reserve(db, leases[0], 100)
    db.settings.daily_budget = db.settings.session_budget = db.settings.run_budget = 0.00015
    db.settings.input_price = 1
    db.settings.cached_price = 0.25
    db.settings.output_price = 2
    db.settings.model_key = SecretStr("fake")
    db.settings.price_date = "2026-12-28"
    assert cost(db.settings, 100, 10, 20) == 105

    def pay(lease):
        try:
            return reserve(db, lease, 100)
        except Problem as exc:
            assert exc.code == "BUDGET_EXHAUSTED"
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        payments = [p for p in pool.map(pay, leases) if p]
    assert len(payments) == 1
    settle(db, payments[0], None)
    assert pay(leases[0]) is None
    settle(db, payments[0], 45)
    settle(db, payments[0], 45)
    assert pay(leases[0])
    with db.transaction() as session:
        day = session.scalar(select(Spend).where(Spend.key.like("day/%")))
        assert day.reserved == 100 and day.charged == 45
