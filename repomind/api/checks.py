"""Explicit consent is the POST itself. Agents cannot create or modify a profile."""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter
from sqlalchemy import select
from sqlalchemy.orm import Session

from repomind.access import authorized, once
from repomind.api import contracts as api
from repomind.api.operations import guard_job
from repomind.api.pagination import Pages
from repomind.api.security import PREFIX, IdempotencyKey, Reader, Writer
from repomind.errors import not_found
from repomind.jobs import enqueue
from repomind.runner.client import available, permitted
from repomind.search.corpus import Data
from repomind.store.schema import Job, TestRun, now

router = APIRouter(tags=["Approved checks"])


@router.get("/snapshots/{snapshot_id}/test-profiles", response_model=api.Page[api.ProfileInfo])
def list_profiles(snapshot_id: str, ctx: Reader, paging: Pages) -> Data:
    ctx.runtime.authorize(ctx.owner, snapshot_id)
    with ctx.db.transaction() as session:
        approved = available(session, ctx.runtime.settings, ctx.owner, snapshot_id)
    return paging.page([p.summary() for p in approved.values()], "profiles", snapshot_id)


@router.post("/test-runs", response_model=api.TestCreated, status_code=202)
def start_checks(body: api.TestBody, ctx: Writer, key: IdempotencyKey) -> Data:
    def check() -> None:
        ctx.runtime.authorize(ctx.owner, body.snapshot_id)

    def create(session: Session) -> Data:
        authorized(session, ctx.owner, body.snapshot_id, lock=True)
        profile = permitted(
            session, ctx.runtime.settings, ctx.owner, body.snapshot_id, body.profile_id
        )
        seconds = min(profile.limits.wall_seconds, ctx.runtime.settings.limits.test_seconds)
        job = enqueue(
            session,
            owner=ctx.owner,
            kind="test",
            request_id=ctx.request_id,
            snapshot_id=body.snapshot_id,
            payload={"image": profile.image},
            deadline=now() + timedelta(seconds=seconds),
        )
        test = TestRun(
            job_id=job.id,
            snapshot_id=body.snapshot_id,
            profile_id=profile.profile_id,
            revision=profile.revision,
        )
        session.add(test)
        session.flush()
        return {"job_id": job.id, "test_run_id": test.id, "status": "queued"}

    return once(
        ctx.db,
        ctx.owner,
        "POST /test-runs",
        key,
        body.model_dump(),
        "test",
        create,
        preflight=check,
    )


@router.get("/test-runs/{test_run_id}", response_model=api.TestInfo)
def test_result(test_run_id: str, ctx: Reader) -> Data:
    with ctx.db.transaction() as session:
        test = session.scalar(
            select(TestRun)
            .join(Job)
            .where(TestRun.id == test_run_id, Job.session_id == ctx.owner, Job.kind == "test")
        )
        if not test:
            raise not_found()
    job = guard_job(ctx, test.job_id)
    with ctx.db.transaction() as session:
        snap, _ = authorized(session, ctx.owner, test.snapshot_id)
        record = session.get(TestRun, test_run_id)
        if not record:
            raise not_found()
        report = record.report or {}
    return {
        "test_run_id": test.id,
        "job_id": job.id,
        "snapshot_id": test.snapshot_id,
        "sha": snap.sha,
        "profile_id": test.profile_id,
        "revision": test.revision,
        "image": job.payload["image"],
        "started_at": job.started_at,
        "ended_at": job.ended_at,
        "status": report.get(
            "status", job.status if job.status in {"running", "queued"} else "infra_error"
        ),
        **{
            field: report.get(field, 0)
            for field in ("passed", "failed", "skipped", "executed", "collected", "duration_ms")
        },
        "checks": report.get("checks", []),
        "log": report.get("log", ""),
        "truncated": report.get("truncated", False),
        "log_url": f"{PREFIX}/test-runs/{test.id}/log",
    }


@router.get("/test-runs/{test_run_id}/log")
def test_log(test_run_id: str, ctx: Reader) -> Data:
    report = test_result(test_run_id, ctx)
    return {"log": report["log"], "truncated": report["truncated"]}
