from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from sqlalchemy import select

from repomind.config import Settings
from repomind.errors import Problem, integrity_error
from repomind.ingest.github import GitHub, Project, Revision
from repomind.jobs import ACTIVE, Task, emit, enqueue, finish, grant_import, owned, subscribers
from repomind.search.encoders import Encoder
from repomind.store.blobs import Storage
from repomind.store.db import Database
from repomind.store.index import PUBLISHED, Reuse, begin_snapshot, publish
from repomind.store.schema import Job, Repository, Snapshot


def github_for_task(settings: Settings, task: Task) -> GitHub:
    return GitHub(
        settings, check=task.reserve_github_read, deadline=time.monotonic() + task.remaining()
    )


def resolve_import(task: Task, github: GitHub) -> None:
    start = time.monotonic()
    task.progress("resolve")
    data = task.lease.payload
    revision = github.resolve(data["url"], data.get("ref"))
    elapsed = round(1000 * (time.monotonic() - start))
    with task.db.transaction(write=True) as session:
        job = owned(session, task.lease)
        snapshot, created = begin_snapshot(
            session, revision, data.get("scope", ""), task.db.settings
        )
        job.snapshot_id = snapshot.id
        job.last_stage = "resolve"
        requests = job.payload.get("github_requests", github.requests)
        job.counters = {
            "sha": revision.sha,
            "repo": revision.project.name,
            "duration_ms": elapsed,
            "requests": requests,
        }
        emit(session, job, "progress", stage="resolve", complete=True, **job.counters)
        if snapshot.status in PUBLISHED:
            job.stage = "publish"
            job.counters = {**job.counters, "reused_snapshot": True}
            grant_import(session, job, snapshot.id)
            finish(session, job, "succeeded", result_id=snapshot.id)
            return
        if created:
            build = enqueue(
                session,
                kind="build",
                owner=None,
                request_id=job.request_id,
                deadline=job.deadline,
                snapshot_id=snapshot.id,
                payload={"resolve": {"duration_ms": elapsed, "requests": requests, "warnings": 0}},
            )
        else:
            existing = session.scalar(
                select(Job).where(
                    Job.snapshot_id == snapshot.id, Job.kind == "build", Job.status.in_(ACTIVE)
                )
            )
            if not existing:
                raise Problem(
                    "SNAPSHOT_NOT_READY", "Индекс ещё не опубликован. Повторите позже.", 503
                )
            build = existing
        job.waiting_for = build.id
        job.lease_until = None
        job.stage = build.stage
        emit(session, job, "state", status="running", stage=build.stage, shared=not created)


def _identity(db: Database, snapshot_id: str) -> tuple[str, Revision, str]:
    with db.transaction() as session:
        snap = session.get(Snapshot, snapshot_id)
        if not snap or snap.status != "building":
            raise integrity_error()
        repo = session.get(Repository, snap.repo_id)
        if not repo or not repo.accessible:
            raise integrity_error()
        return repo.id, Revision(Project(repo.external_id, repo.name, ""), snap.sha), snap.scope


def build_import(
    task: Task, github: GitHub, store: Storage, encoder: Encoder | None = None
) -> None:
    snapshot_id = task.lease.snapshot_id
    assert snapshot_id
    repo_id, revision, scope = _identity(task.db, snapshot_id)
    builder = Reuse(task.db, repo_id).builder(encoder)
    builder.stages["resolve"] = task.lease.payload["resolve"]
    builder.progress = task.progress
    with builder.stage("acquire") as info:
        entries, complete = github.acquire(revision, scope)
        acquired = github.requests
        info.update(
            requests=acquired, previous_requests=task.lease.payload.get("github_requests", 0)
        )
    # A fallback tree and its eligible blobs are fetched as the filter consumes entries.
    before = 0.0 if complete else github.transfer_ms

    def lazy_reads() -> dict[str, int]:
        return {
            "requests": github.requests - acquired,
            "transfer_ms": round(github.transfer_ms - before),
        }

    result = builder.build(entries, scope, complete, lazy_reads=None if complete else lazy_reads)
    task.progress("publish")
    with task.db.transaction(write=True) as session:
        job = owned(session, task.lease)
        if not subscribers(session, job):
            finish(session, job, "cancelled")
            return
        snap = publish(session, snapshot_id, result, task.db.settings, store)
        # Re-check at the commit fence, even if the insert was slow.
        owned(session, task.lease)
        job.last_stage = "publish"
        job.counters = {**job.counters, "snapshot_status": snap.status}
        finish(session, job, "succeeded", result_id=snapshot_id)


def prepare(
    db: Database,
    store: Storage,
    rev: Revision,
    tag: str,
    acquire: Callable[..., Any],
    *,
    scope: str = "",
    encoder: Encoder | None = None,
    progress: Callable[..., None] | None = None,
) -> Snapshot:
    """Operator-only bootstrap for previously approved inputs. No guest can request pinning."""
    with db.transaction(write=True) as session:
        snap, created = begin_snapshot(session, rev, scope, db.settings)
        if not created:
            if snap.status not in PUBLISHED:
                raise Problem("SNAPSHOT_NOT_READY", "Снимок собирается.", 409)
            snap.pinned = True
            snap.tag = tag
            return snap
    try:
        builder = Reuse(db, snap.repo_id).builder(encoder)
        builder.progress = progress
        with builder.stage("acquire"):
            entries, complete = acquire(rev, scope)
        build = builder.build(entries, scope, complete)
        with db.transaction(write=True) as session:
            published = publish(session, snap.id, build, db.settings, store)
            published.pinned = True
            published.tag = tag
            return published
    except Exception:
        with db.transaction(write=True) as session:
            stored = session.get(Snapshot, snap.id, with_for_update=True)
            if stored and stored.status == "building":
                stored.status = "failed"
        raise
