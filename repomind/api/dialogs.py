"""Conversation-scoped history, validated feedback and derived downloads."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Query
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.responses import JSONResponse, Response

from repomind.access import authorized, guest
from repomind.api import contracts as api
from repomind.api.export import document, markdown
from repomind.api.operations import guard_job
from repomind.api.pagination import Pages
from repomind.api.security import Context, Reader, Writer
from repomind.errors import Problem, not_found
from repomind.ingest.content import redact
from repomind.jobs import own_job
from repomind.maintenance import delete_conversation
from repomind.runs import conversation
from repomind.search.corpus import Data
from repomind.store.schema import Change, Conversation, EvidenceRow, Feedback, Job, Run, now

router = APIRouter(tags=["Conversations"])


def feedback_info(row: Feedback) -> Data:
    return {
        "rating": row.rating,
        "comment": row.comment,
        "reason": row.reason,
        "evidence_id": row.evidence_id,
    }


def _state(job: Job) -> str:
    return "completed" if job.status == "succeeded" else job.status


def _get(session: Session, owner: str, run_id: str) -> tuple[Job, Run]:
    job = own_job(session, owner, run_id, run=True)
    record = session.get(Run, run_id)
    if not record:
        raise not_found()
    return job, record


def _info(session: Session, ctx: Context, key: str) -> Data:
    job, run = _get(session, ctx.owner, key)
    feedback = session.get(Feedback, (ctx.owner, key))
    return {
        "run_id": run.id,
        "snapshot_id": run.snapshot_id,
        "base_snapshot_id": run.base_snapshot_id,
        "conversation_id": run.conversation_id,
        "selected_node_id": run.selected_node_id,
        "question": run.question,
        "mode": run.mode,
        "effective_mode": run.effective_mode,
        "status": _state(job),
        "stage": job.stage,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "ended_at": job.ended_at,
        "usage": run.usage,
        "versions": run.versions,
        "error": job.error,
        "answer": run.answer if job.status == "succeeded" else None,
        "feedback": feedback_info(feedback) if feedback else None,
    }


@router.get("/runs/{run_id}", response_model=api.RunInfo, response_model_exclude_unset=True)
def get_run(run_id: str, ctx: Reader) -> Data:
    guard_job(ctx, run_id, run=True)
    with ctx.db.transaction() as session:
        return _info(session, ctx, run_id)


@router.get("/conversations", response_model=api.Page[api.ConversationInfo])
def conversations(ctx: Reader, paging: Pages) -> Data:
    with ctx.db.transaction() as session:
        rows = list(
            session.scalars(
                select(Conversation)
                .where(Conversation.session_id == ctx.owner)
                .order_by(Conversation.updated_at.desc(), Conversation.id)
            )
        )
        latest: dict[str, Job] = {}
        for job, dialog_id in session.execute(
            select(Job, Run.conversation_id)
            .join(Run)
            .where(Job.session_id == ctx.owner)
            .order_by(Job.created_at.desc(), Job.id)
        ):
            latest.setdefault(dialog_id, job)
    visible = []
    for row in rows:
        try:
            snap, repo = ctx.authorize(row.snapshot_id)
        except Problem as exc:
            if exc.status != 404:
                raise
            continue
        last = latest.get(row.id)
        ctx.conversations.add(row.id)
        visible.append(
            {
                "conversation_id": row.id,
                "snapshot_id": row.snapshot_id,
                "title": row.title,
                "created_at": row.created_at,
                "updated_at": row.updated_at,
                "repo": repo.name,
                "sha": snap.sha,
                "last_run_id": last.id if last else None,
                "status": _state(last) if last else None,
            }
        )
    return paging.page(visible, "conversations", "updated-desc")


@router.get(
    "/conversations/{conversation_id}/runs",
    response_model=api.Page[api.RunInfo],
    response_model_exclude_unset=True,
)
def conversation_runs(conversation_id: str, ctx: Reader, paging: Pages) -> Data:
    """Oldest first. The client can follow next_cursor while it is non-null."""
    with ctx.db.transaction() as session:
        dialog = conversation(session, ctx.owner, conversation_id)
        rows = list(
            session.execute(
                select(Run.id, Run.base_snapshot_id)
                .where(Run.conversation_id == dialog.id)
                .order_by(Run.created_at, Run.id)
            )
        )
    for snap in {dialog.snapshot_id, *(base for _, base in rows if base)}:
        ctx.authorize(snap)
    ctx.conversations.add(conversation_id)
    page = paging.page([row[0] for row in rows], "dialog", conversation_id, "created-asc")
    with ctx.db.transaction(write=True) as session:
        user = guest(session, ctx.owner, lock=True)
        dialog = conversation(session, ctx.owner, conversation_id, lock=True)
        user.last_used_at = now()
        dialog.last_used_at = now()
        page["items"] = [_info(session, ctx, key) for key in page["items"]]
    return page


@router.delete("/conversations/{conversation_id}", response_model=api.Acknowledged, status_code=202)
def remove_conversation(conversation_id: str, ctx: Writer) -> Data:
    with ctx.db.transaction(write=True) as session:
        delete_conversation(session, ctx.owner, conversation_id)
    return {"status": "deleted"}


@router.put("/runs/{run_id}/feedback", response_model=api.FeedbackBody)
def update_feedback(run_id: str, body: api.FeedbackBody, ctx: Writer) -> Data:
    guard_job(ctx, run_id, run=True)
    with ctx.db.transaction(write=True) as session:
        guest(session, ctx.owner, lock=True)
        job, run = _get(session, ctx.owner, run_id)
        if job.status != "succeeded":
            raise Problem("RUN_NOT_COMPLETED", "Сначала дождитесь готового ответа.", 409)
        if body.evidence_id and not session.get(EvidenceRow, (run_id, body.evidence_id)):
            raise Problem(
                "INVALID_EVIDENCE", "Выберите источник из этого ответа.", field="evidence_id"
            )
        previous = session.get(Feedback, (ctx.owner, run.id))
        row = previous or Feedback(session_id=ctx.owner, run_id=run.id)
        row.rating = body.rating
        row.comment = redact(body.comment) if body.comment else None
        row.reason = body.reason
        row.evidence_id = body.evidence_id
        row.updated_at = now()
        session.add(row)
        return feedback_info(row)


@router.get("/runs/{run_id}/changes", response_model=api.Changes, response_model_exclude_unset=True)
def changes(run_id: str, ctx: Reader, paging: Pages) -> Data:
    guard_job(ctx, run_id, run=True)
    with ctx.db.transaction() as session:
        job, run = _get(session, ctx.owner, run_id)
        if (
            job.status != "succeeded"
            or run.effective_mode != "compare"
            or not run.answer
            or not run.answer.get("comparison")
        ):
            raise Problem("COMPARISON_REQUIRED", "Откройте завершённое сравнение двух версий.", 409)
        query = ("changes", run_id, "path")
        offset = paging.start(*query)
        rows = session.scalars(
            select(Change.data)
            .where(Change.run_id == run_id, Change.position >= offset)
            .order_by(Change.position)
            .limit(paging.limit + 1)
        ).all()
        return {**paging.window(rows, offset, *query), "comparison": run.answer["comparison"]}


@router.get(
    "/runs/{run_id}/export",
    responses={
        200: {
            "content": {
                "application/json": {"schema": {"type": "object"}},
                "text/markdown": {"schema": {"type": "string"}},
            }
        }
    },
)
def export_run(
    run_id: str,
    ctx: Reader,
    format_: Annotated[Literal["md", "json"], Query(alias="format")] = "md",
) -> Response:
    guard_job(ctx, run_id, run=True)
    with ctx.db.transaction() as session:
        info = _info(session, ctx, run_id)
        if not info["answer"]:
            raise Problem("RUN_NOT_COMPLETED", "Выгрузка доступна после завершения анализа.", 409)
        snap, repo = authorized(session, ctx.owner, info["snapshot_id"])
        base = (
            authorized(session, ctx.owner, info["base_snapshot_id"])[0]
            if info["base_snapshot_id"]
            else None
        )
        clean = document(info, snap, repo, base)
    name = f"repomind-{snap.sha[:12]}.{format_}"
    headers = {"Content-Disposition": f'attachment; filename="{name}"'}
    if format_ == "json":
        return JSONResponse(clean, headers=headers)
    return Response(markdown(clean), media_type="text/markdown", headers=headers)
