"""SSE playback reads the durable journal. A disconnected reader never owns a job."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import APIRouter, Header
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse

from repomind.access import guest
from repomind.api.operations import guard_job
from repomind.api.security import Context, Reader
from repomind.errors import Problem
from repomind.jobs import TERMINAL, own_job
from repomind.store.schema import Event

router = APIRouter(tags=["Events"])
LastEvent = Annotated[str | None, Header(alias="Last-Event-ID")]
RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "content": {
            "text/event-stream": {
                "schema": {"type": "string"},
                "example": 'id: 4\nevent: tool_finished\ndata: {"name":"read_source","duration_ms":9,"evidence_count":1}\n\n',
            }
        }
    },
    410: {"description": "EVENT_CURSOR_EXPIRED. Read the current job or run before reconnecting."},
}


def _expired() -> Problem:
    return Problem(
        "EVENT_CURSOR_EXPIRED", "Журнал изменился. Получите текущее состояние операции.", 410
    )


def _batch(ctx: Context, key: str, is_run: bool, offset: int) -> tuple[list[Event], bool]:
    previous = guard_job(ctx, key, run=is_run)
    with ctx.db.transaction() as session:
        guest(session, ctx.owner)
        job = own_job(session, ctx.owner, key, run=is_run)
        end = job.event_seq
        if offset < 0 or offset > end:
            raise _expired()
        events = list(
            session.scalars(
                select(Event)
                .where(
                    Event.job_id == key,
                    Event.seq > offset,
                    Event.seq <= end,
                )
                .order_by(Event.seq)
                .limit(64)
            )
        )
        if len(events) != min(64, end - offset) or any(
            row.seq != offset + i for i, row in enumerate(events, 1)
        ):
            raise _expired()
        finished = job.status in TERMINAL and offset + len(events) == end
    if job.status != previous.status and job.kind == "import" and job.status == "succeeded":
        guard_job(ctx, key)
    return events, finished


def _frame(event: Event) -> str:
    data = json.dumps(event.data, ensure_ascii=False, separators=(",", ":"))
    return f"id: {event.seq}\nevent: {event.type}\ndata: {data}\n\n"


def stream(ctx: Context, key: str, is_run: bool, last: str | None) -> StreamingResponse:
    if last and not re.fullmatch(r"[0-9]{1,15}", last):
        raise Problem(
            "INVALID_EVENT_CURSOR", "Укажите числовой Last-Event-ID.", field="Last-Event-ID"
        )
    start = int(last or 0)
    # Authorization and gap detection must finish before the HTTP headers are sent.
    initial = _batch(ctx, key, is_run, start)

    async def playback() -> AsyncIterator[str]:
        offset = start
        batch, complete = initial
        ping = time.monotonic()
        while True:
            for event in batch:
                offset = event.seq
                yield _frame(event)
                if event.type in {"result", "cancelled", "failed"}:
                    return
            if complete:
                return
            if time.monotonic() - ping >= 12:
                yield ": keep-alive\n\n"
                ping = time.monotonic()
            if len(batch) < 64:
                await asyncio.sleep(ctx.runtime.settings.poll_seconds)
            try:
                batch, complete = await run_in_threadpool(_batch, ctx, key, is_run, offset)
            except Problem:
                # The next GET will return an ordinary 401, 404, 410 or transient error.
                return

    return StreamingResponse(
        playback(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"}
    )


@router.get("/jobs/{job_id}/events", response_class=StreamingResponse, responses=RESPONSES)
def job_events(job_id: str, ctx: Reader, last_event_id: LastEvent = None) -> StreamingResponse:
    return stream(ctx, job_id, False, last_event_id)


@router.get("/runs/{run_id}/events", response_class=StreamingResponse, responses=RESPONSES)
def run_events(run_id: str, ctx: Reader, last_event_id: LastEvent = None) -> StreamingResponse:
    return stream(ctx, run_id, True, last_event_id)
