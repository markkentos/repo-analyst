"""Leased jobs, per-owner event streams and terminal transitions."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from repomind.errors import Problem, expired, import_limit, not_found, timed_out
from repomind.store.db import Database
from repomind.store.schema import (
    Access,
    Event,
    Guest,
    Job,
    Observation,
    Reservation,
    Run,
    Snapshot,
    TestRun,
    now,
    uid,
)
from repomind.telemetry import propagation

ACTIVE = ("queued", "running")
TERMINAL = ("succeeded", "failed", "cancelled")
EVENT_TYPES = {
    "state",
    "progress",
    "tool_started",
    "tool_finished",
    "result",
    "failed",
    "cancelled",
}
log = logging.getLogger(__name__)


class LostLease(Exception):
    """Stop processing. Only the current owner can publish or emit a failure."""


@dataclass(frozen=True)
class Lease:
    id: str
    kind: str
    generation: int
    request_id: str
    session_id: str | None
    snapshot_id: str | None
    deadline: datetime
    payload: dict[str, Any]
    traceparent: str | None = None


def own_job(
    session: Session, owner: str, job_id: str, *, run: bool = False, lock: bool = False
) -> Job:
    job = session.get(Job, job_id, with_for_update=lock, populate_existing=lock)
    if not job or job.session_id != owner or (job.kind == "run") != run:
        raise not_found()
    return job


def emit(session: Session, job: Job, kind: str, **data: Any) -> None:
    if kind not in EVENT_TYPES or (
        job.status in TERMINAL and kind not in {"result", "cancelled", "failed"}
    ):
        raise ValueError("Invalid event transition")
    job.event_seq += 1
    session.add(Event(job_id=job.id, seq=job.event_seq, type=kind, data=data))


def enqueue(
    session: Session,
    *,
    kind: str,
    owner: str | None,
    request_id: str,
    deadline: datetime,
    payload: dict[str, Any] | None = None,
    snapshot_id: str | None = None,
) -> Job:
    job = Job(
        id=uid(),
        kind=kind,
        session_id=owner,
        payload=payload or {},
        snapshot_id=snapshot_id,
        request_id=request_id,
        traceparent=propagation(),
        deadline=deadline,
    )
    session.add(job)
    session.flush()
    emit(session, job, "state", status="queued", stage="queued")
    return job


def subscribers(session: Session, build: Job) -> list[Job]:
    return list(
        session.scalars(
            select(Job)
            .where(
                Job.waiting_for == build.id,
                Job.status == "running",
            )
            .order_by(Job.id)
            .with_for_update()
        )
    )


def grant_import(session: Session, job: Job, snapshot_id: str) -> None:
    assert job.session_id
    row = session.get(Access, (job.session_id, snapshot_id))
    if row:
        row.imported = True
        row.last_used_at = now()
    else:
        session.add(Access(session_id=job.session_id, snapshot_id=snapshot_id, imported=True))


def finish(
    session: Session,
    job: Job,
    status: str,
    *,
    result_id: str | None = None,
    error: Problem | None = None,
) -> None:
    if job.status in TERMINAL or status not in TERMINAL:
        raise LostLease
    job.status = status
    job.lease_until = None
    job.ended_at = now()
    job.result_id = result_id
    job.error = error.public(job.request_id, job.stage) if error else None
    if status == "succeeded":
        emit(
            session,
            job,
            "result",
            id=result_id,
            status="completed" if job.kind == "run" else status,
        )
    elif status == "cancelled":
        emit(session, job, "cancelled", status=status)
    else:
        emit(session, job, "failed", status=status, error=job.error)
    session.add(
        Observation(
            operation=job.kind,
            stage=job.stage,
            result=error.code if error else status,
            duration_ms=(job.ended_at - job.created_at).total_seconds() * 1000,
            counters={
                "attempts": job.generation,
                "technical": int(
                    bool(error and (error.status >= 500 or error.code == "INDEX_INTEGRITY_ERROR"))
                ),
                "failed": int(status == "failed"),
            },
        )
    )
    if (
        job.kind == "run"
        and error
        and error.details
        and isinstance(error.details.get("usage"), dict)
    ):
        run = session.get(Run, job.id)
        if run:
            run.usage = error.details["usage"]
            session.add(
                Observation(
                    operation="analysis",
                    stage=run.effective_mode,
                    result="failed",
                    duration_ms=(job.ended_at - job.created_at).total_seconds() * 1000,
                    counters={k: v for k, v in run.usage.items() if isinstance(v, int)},
                )
            )
    if job.kind == "test" and status != "succeeded":
        test = session.scalar(select(TestRun).where(TestRun.job_id == job.id))
        if test and not test.report:
            test.report = {
                "status": "cancelled"
                if status == "cancelled"
                else "timed_out"
                if error and error.code == "TIMEOUT"
                else "infra_error"
            }
    if job.kind != "build":
        return
    if status != "succeeded":
        snapshot = session.get(Snapshot, job.snapshot_id)
        if snapshot and snapshot.status == "building":
            snapshot.status = "failed"
    for subscriber in subscribers(session, job):
        subscriber.stage = job.stage
        subscriber.counters = {**subscriber.counters, **job.counters}
        guest = session.get(Guest, subscriber.session_id)
        if not guest or guest.revoked_at or guest.expires_at <= now():
            finish(session, subscriber, "cancelled")
        elif subscriber.deadline <= now():
            finish(session, subscriber, "failed", error=timed_out())
        else:
            if status == "succeeded" and result_id:
                grant_import(session, subscriber, result_id)
            finish(session, subscriber, status, result_id=result_id, error=error)


def cancel(session: Session, job: Job) -> int:
    if job.status == "cancelled":
        return 200
    if job.status in TERMINAL:
        raise Problem("ALREADY_FINISHED", "Операция уже завершилась.", 409)
    finish(session, job, "cancelled")
    return 202


def cancel_dependents(session: Session, snapshots: list[str]) -> None:
    """Close the leases of every affected operation, including follow-ups to comparisons."""
    if not snapshots:
        return
    dialogs = select(Run.conversation_id).where(Run.base_snapshot_id.in_(snapshots))
    related = select(Run.id).where(Run.conversation_id.in_(dialogs))
    active = session.scalars(
        select(Job)
        .where(
            or_(Job.snapshot_id.in_(snapshots), Job.id.in_(related)),
            Job.status.in_(ACTIVE),
        )
        .order_by(Job.id)
        .with_for_update()
    )
    for job in active:
        if job.status in ACTIVE:
            cancel(session, job)
            session.flush()


def owned(session: Session, lease: Lease, *, lock: bool = True, allow_timeout: bool = False) -> Job:
    job = session.get(Job, lease.id, populate_existing=True, with_for_update=lock)
    if (
        not job
        or job.status != "running"
        or job.generation != lease.generation
        or not job.lease_until
        or job.lease_until <= now()
        or job.waiting_for
    ):
        raise LostLease
    if not allow_timeout and job.deadline <= now():
        raise timed_out()
    return job


def _abandoned(session: Session, job: Job) -> Problem | None:
    if job.deadline <= now():
        return timed_out()
    if job.kind == "test" and job.generation:
        return Problem(
            "WORKER_LOST",
            "Связь с исполнителем потеряна. Повторный запуск требует нового подтверждения.",
            503,
        )
    if job.generation >= 3:
        return Problem(
            "WORKER_LOST",
            "Обработчик трижды потерял задание.",
            503,
            details={"last_stage": job.last_stage},
        )
    # A previous paid attempt may have already consumed the run allowance.
    if (
        job.generation
        and job.kind == "run"
        and session.scalar(select(Reservation.id).where(Reservation.operation == job.id).limit(1))
    ):
        return Problem("PAYMENT_REVIEW", "Нужна сверка предыдущего вызова. Повтор остановлен.", 409)
    return None


def claim(
    db: Database, kinds: tuple[str, ...] = ("import", "build", "run", "test")
) -> Lease | None:
    with db.transaction(write=True) as session:
        candidate = (
            select(Job)
            .where(
                Job.kind.in_(kinds),
                Job.waiting_for.is_(None),
                or_(
                    Job.status == "queued",
                    and_(
                        Job.status == "running", or_(Job.lease_until < now(), Job.deadline <= now())
                    ),
                ),
            )
            .order_by(Job.created_at, Job.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        job = session.scalar(candidate)
        if not job:
            return None
        error = _abandoned(session, job)
        if error:
            finish(session, job, "failed", error=error)
            return None
        if job.kind == "build" and not subscribers(session, job):
            finish(session, job, "cancelled")
            return None
        if job.session_id:
            guest = session.get(Guest, job.session_id)
            if not guest or guest.revoked_at or guest.expires_at <= now():
                finish(session, job, "cancelled")
                return None
        job.status = "running"
        job.generation += 1
        job.started_at = job.started_at or now()
        job.lease_until = now() + timedelta(seconds=db.settings.lease_seconds)
        emit(session, job, "state", status="running", attempt=job.generation, stage=job.stage)
        return Lease(
            job.id,
            job.kind,
            job.generation,
            job.request_id,
            job.session_id,
            job.snapshot_id,
            job.deadline,
            job.payload,
            job.traceparent,
        )


class Task:
    def __init__(self, db: Database, lease: Lease):
        self.db = db
        self.lease = lease
        self.stopped = threading.Event()
        self.usage: dict[str, Any] | None = None
        self.last_report = 0.0
        self.last_stage = ""

    def _active(self, session: Session, *, lock: bool) -> Job:
        if self.remaining() <= 0:
            raise timed_out()
        if self.stopped.is_set():
            raise LostLease
        job = owned(session, self.lease, lock=lock)
        if self.lease.session_id:
            user = session.get(Guest, self.lease.session_id)
            if not user or user.expires_at <= now() or user.revoked_at is not None:
                raise expired()
        return job

    def check(self) -> None:
        with self.db.transaction() as session:
            self._active(session, lock=False)

    def reserve_github_read(self) -> None:
        """A new lease or a switch from resolution to a shared build must not reset the cap."""
        with self.db.transaction(write=True) as session:
            job = self._active(session, lock=True)
            previous = job.payload.get("resolve", {}).get("requests", 0)
            used = job.payload.get("github_requests", 0)
            if previous + used >= self.db.settings.limits.github_requests:
                raise import_limit("github_requests")
            job.payload = {**job.payload, "github_requests": used + 1}

    def remaining(self) -> float:
        return max(0, (self.lease.deadline - now()).total_seconds())

    def _heartbeat(self) -> None:
        while not self.stopped.wait(self.db.settings.heartbeat_seconds):
            try:
                with self.db.transaction(write=True) as session:
                    renewed = session.scalar(
                        update(Job)
                        .where(
                            Job.id == self.lease.id,
                            Job.status == "running",
                            Job.generation == self.lease.generation,
                            Job.lease_until > now(),
                            Job.waiting_for.is_(None),
                            Job.deadline > now(),
                        )
                        .values(
                            lease_until=now() + timedelta(seconds=self.db.settings.lease_seconds)
                        )
                        .returning(Job.id)
                    )
                    if not renewed:
                        self.stopped.set()
            except Exception:
                log.warning("lease.renew_failed", extra={"request_id": self.lease.request_id})
                self.stopped.set()

    @contextmanager
    def heartbeat(self) -> Iterator[None]:
        thread = threading.Thread(target=self._heartbeat, daemon=True)
        thread.start()
        try:
            yield
        finally:
            self.stopped.set()
            thread.join(timeout=2)

    def event(self, kind: str, stage: str, **data: Any) -> None:
        with self.db.transaction(write=True) as session:
            job = owned(session, self.lease)
            targets = [job]
            if job.kind == "build":
                followers = subscribers(session, job)
                if not followers:
                    finish(session, job, "cancelled")
                    self.stopped.set()
                    return
                targets.extend(followers)
            for target in targets:
                target.stage = stage
                if kind == "progress":
                    target.counters = {**target.counters, **data}
                    if data.get("complete"):
                        target.last_stage = stage
                emit(session, target, kind, stage=stage, **data)
        self.last_report = time.monotonic()
        self.last_stage = stage

    def progress(self, stage: str, counters: dict[str, Any] | None = None) -> None:
        counts = counters or {}
        if (
            stage == self.last_stage
            and not counts.get("complete")
            and time.monotonic() - self.last_report < 0.4
        ):
            return
        self.event("progress", stage, **counts)
        if self.stopped.is_set():
            raise LostLease

    def fail(self, error: Problem) -> None:
        try:
            with self.db.transaction(write=True) as session:
                job = owned(session, self.lease, allow_timeout=True)
                # Final checks and publishing can still time out after generation has returned.
                if job.kind == "run" and self.usage is not None:
                    error.details = {**(error.details or {}), "usage": self.usage}
                finish(session, job, "failed", error=error)
        except LostLease:
            pass
