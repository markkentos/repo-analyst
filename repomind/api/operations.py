"""Guest sessions and creation, querying and cancellation of long-running operations."""

from __future__ import annotations

from datetime import timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from repomind import billing
from repomind.access import COOKIE, csrf, digest, guest, issue, once, quota, revoke
from repomind.agent.intent import MODES
from repomind.api import contracts as api
from repomind.api.pagination import Pages
from repomind.api.security import (
    COOKIE_AUTH,
    PREFIX,
    Context,
    IdempotencyKey,
    Reader,
    Writer,
    clear_cookie,
)
from repomind.errors import expired, not_found
from repomind.ingest.paths import normalize_ref, normalize_scope, repository_name
from repomind.jobs import cancel, enqueue, own_job
from repomind.runs import enqueue_run
from repomind.runtime import Runtime
from repomind.search.corpus import Data
from repomind.store.schema import Job, Run, TestRun, now

router = APIRouter(tags=["Operations"])


@router.get("/session", response_model=api.SessionInfo)
def session_info(
    request: Request, response: Response, token: Annotated[str | None, Depends(COOKIE_AUTH)]
) -> Data:
    """Issue a guest cookie or read its fixed expiration. Use csrf_token in X-CSRF-Token."""
    rt: Runtime = request.app.state.runtime
    config = rt.settings
    with rt.db.transaction(write=True) as session:
        if token is None:
            user, token = issue(session)
            response.set_cookie(
                COOKIE,
                token,
                max_age=86400,
                path=PREFIX,
                secure=True,
                httponly=True,
                samesite="lax",
            )
        else:
            if len(token) > 100 or not token.isascii():
                raise expired()
            user = guest(session, digest(token), lock=True)
            user.last_used_at = now()
    generator = config.generator
    if generator == "remote" and not billing.enabled(config):
        generator = "disabled"
    return {
        "expires_at": user.expires_at,
        "csrf_token": csrf(token),
        "quotas": quota(config, user),
        "limits": config.limits,
        "capabilities": {
            "generator": generator,
            "encoder": config.encoder,
            "model": config.model_name if generator in {"remote", "local"} else None,
            "external_generation": generator == "remote",
            "test_runner": bool(config.runner_url),
            "modes": list(MODES),
            "history": True,
        },
    }


@router.delete("/session", response_model=api.Acknowledged, status_code=202)
def revoke_session(ctx: Writer, response: Response) -> Data:
    with ctx.db.transaction(write=True) as session:
        revoke(session, guest(session, ctx.owner, lock=True))
    clear_cookie(response)
    return {"status": "revoked"}


@router.post("/imports", response_model=api.JobCreated, status_code=202)
def import_project(body: api.ImportBody, ctx: Writer, key: IdempotencyKey) -> Data:
    """Resolve the supplied ref once and index only its public tree."""
    data = {
        "url": "https://github.com/" + repository_name(body.url).lower(),
        "scope": normalize_scope(body.scope),
        "ref": normalize_ref(body.ref),
    }

    def create(session: Session) -> Data:
        job = enqueue(
            session,
            kind="import",
            owner=ctx.owner,
            request_id=ctx.request_id,
            deadline=now() + timedelta(seconds=ctx.runtime.settings.limits.import_seconds),
            payload=data,
        )
        return {"job_id": job.id, "snapshot_id": None, "status": "queued"}

    return once(ctx.db, ctx.owner, "POST /imports", key, data, "import", create)


@router.post("/runs", response_model=api.RunCreated, status_code=202)
def create_run(body: api.RunBody, ctx: Writer, key: IdempotencyKey) -> Data:
    """Start an analysis or continue a conversation tied to the same target snapshot."""
    data = body.model_dump()

    def check() -> None:
        for snap in {body.snapshot_id, body.base_snapshot_id or body.snapshot_id}:
            ctx.runtime.authorize(ctx.owner, snap)

    def create(session: Session) -> Data:
        return enqueue_run(session, ctx.runtime.settings, ctx.owner, ctx.request_id, **data)

    return once(ctx.db, ctx.owner, "POST /runs", key, data, "run", create, preflight=check)


def guard_job(ctx: Context, job_id: str, *, run: bool = False) -> Job:
    """Check ownership before resolving any derived references, including after reconnect."""
    with ctx.db.transaction() as session:
        guest(session, ctx.owner)
        job = own_job(session, ctx.owner, job_id, run=run)
        snapshots = set()
        if job.snapshot_id and (job.kind != "import" or job.status == "succeeded"):
            snapshots.add(job.snapshot_id)
        if run:
            record = session.get(Run, job_id)
            if not record:
                raise not_found()
            if record.base_snapshot_id:
                snapshots.add(record.base_snapshot_id)
    for snap in snapshots:
        ctx.authorize(snap)
    ctx.jobs.add(job_id)
    return job


def job_info(ctx: Context, job_id: str) -> Data:
    job = guard_job(ctx, job_id)
    test_id = None
    if job.kind == "test":
        with ctx.db.transaction() as session:
            test_id = session.scalar(select(TestRun.id).where(TestRun.job_id == job.id))
    return {
        "job_id": job.id,
        "status": job.status,
        "kind": job.kind,
        "stage": job.stage,
        "counters": job.counters,
        "snapshot_id": job.snapshot_id,
        "result_id": job.result_id,
        "error": job.error,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "ended_at": job.ended_at,
        "test_run_id": test_id,
        # A lease may add internal accounting data to the durable payload.
        "requested": (
            {key: job.payload[key] for key in api.ImportBody.model_fields if key in job.payload}
            if job.kind == "import"
            else None
        ),
    }


@router.get("/jobs/{job_id}", response_model=api.JobInfo, response_model_exclude_unset=True)
def get_job(job_id: str, ctx: Reader) -> Data:
    return job_info(ctx, job_id)


@router.get("/jobs", response_model=api.Page[api.JobInfo], response_model_exclude_unset=True)
def get_jobs(ctx: Reader, paging: Pages, kind: Literal["import", "test"] | None = None) -> Data:
    with ctx.db.transaction() as session:
        ids = session.scalars(
            select(Job.id)
            .where(
                Job.session_id == ctx.owner, Job.kind.in_([kind] if kind else ["import", "test"])
            )
            .order_by(Job.created_at.desc(), Job.id)
        ).all()
    page = paging.page(ids, "jobs", kind)
    page["items"] = [job_info(ctx, job_id) for job_id in page["items"]]
    return page


def _cancel(ctx: Context, job_id: str, response: Response, run: bool) -> Data:
    with ctx.db.transaction(write=True) as session:
        guest(session, ctx.owner, lock=True)
        job = own_job(session, ctx.owner, job_id, run=run, lock=True)
        response.status_code = cancel(session, job)
    return {"status": "cancelled"}


@router.post(
    "/jobs/{job_id}/cancel",
    response_model=api.Acknowledged,
    status_code=202,
    responses={200: {"model": api.Acknowledged}},
)
def cancel_job(job_id: str, ctx: Writer, response: Response) -> Data:
    return _cancel(ctx, job_id, response, False)


@router.post(
    "/runs/{run_id}/cancel",
    response_model=api.Acknowledged,
    status_code=202,
    responses={200: {"model": api.Acknowledged}},
)
def cancel_run(run_id: str, ctx: Writer, response: Response) -> Data:
    return _cancel(ctx, run_id, response, True)
