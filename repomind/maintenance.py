from __future__ import annotations

import time
from datetime import timedelta

from sqlalchemy import delete, or_, select, update
from sqlalchemy.orm import Session

from repomind.access import DAY, authorized, guest
from repomind.errors import Problem, not_found
from repomind.jobs import ACTIVE, cancel, finish
from repomind.store.blobs import Storage
from repomind.store.db import Database
from repomind.store.index import storage_lock
from repomind.store.schema import (
    Access,
    Conversation,
    Guest,
    Job,
    Observation,
    Reservation,
    Run,
    Snapshot,
    SourceFile,
    Spend,
    Window,
    now,
)


def delete_conversation(session: Session, owner: str, conversation_id: str) -> None:
    guest(session, owner, lock=True)
    dialog = session.get(Conversation, conversation_id, with_for_update=True)
    if not dialog or dialog.session_id != owner:
        raise not_found()
    linked = session.scalars(
        select(Job)
        .join(Run)
        .where(Run.conversation_id == dialog.id)
        .order_by(Job.id)
        .with_for_update()
    )
    for job in linked:
        if job.status in ACTIVE:
            cancel(session, job)
            session.flush()
        session.delete(job)
    session.delete(dialog)


def withdraw(session: Session, snapshot_id: str) -> None:
    """Immediately close an operator-selected publication, including its active comparisons."""
    snapshot = session.get(Snapshot, snapshot_id, with_for_update=True)
    if not snapshot:
        raise not_found()
    snapshot.pinned = False
    snapshot.status = "deleting"
    session.flush()
    references = select(Run.id).where(Run.base_snapshot_id == snapshot.id)
    active = session.scalars(
        select(Job)
        .where(
            or_(Job.snapshot_id == snapshot.id, Job.id.in_(references)),
            Job.status.in_(ACTIVE),
        )
        .order_by(Job.id)
        .with_for_update()
    )
    for job in active:
        if job.status in ACTIVE:
            cancel(session, job)
            session.flush()


def detach(session: Session, owner: str, snapshot_id: str) -> None:
    guest(session, owner, lock=True)
    snap, _ = authorized(session, owner, snapshot_id, lock=True)
    access = session.get(Access, (owner, snapshot_id))
    if not access or not access.imported:
        raise not_found()
    dialog = session.scalar(
        select(Conversation.id)
        .where(
            Conversation.session_id == owner,
            or_(
                Conversation.snapshot_id == snap.id,
                Conversation.id.in_(
                    select(Run.conversation_id).where(Run.base_snapshot_id == snap.id)
                ),
            ),
        )
        .limit(1)
    )
    active = session.scalar(
        select(Job.id)
        .where(
            Job.session_id == owner,
            Job.snapshot_id == snap.id,
            Job.status.in_(ACTIVE),
        )
        .limit(1)
    )
    if dialog or active:
        raise Problem(
            "SNAPSHOT_IN_USE", "Сначала завершите операции и удалите зависимые диалоги.", 409
        )
    session.delete(access)
    session.flush()
    if not snap.pinned and not session.scalar(
        select(Access.session_id).where(Access.snapshot_id == snap.id).limit(1)
    ):
        snap.status = "deleting"


def _close_data(session: Session) -> None:
    cutoff = now() - DAY
    expired = select(Guest.id).where(
        or_(Guest.revoked_at.is_not(None), Guest.last_used_at <= cutoff)
    )
    session.execute(delete(Guest).where(Guest.id.in_(expired)))
    # An unattended operator build must never block future imports indefinitely.
    live = select(Job.snapshot_id).where(Job.status.in_(ACTIVE), Job.snapshot_id.is_not(None))
    session.execute(
        update(Snapshot)
        .where(
            Snapshot.pinned.is_(False), Snapshot.last_used_at <= cutoff, Snapshot.id.not_in(live)
        )
        .values(status="deleting")
    )
    session.execute(
        update(Snapshot)
        .where(
            Snapshot.status == "building",
            Snapshot.created_at < now() - timedelta(hours=1),
            Snapshot.id.not_in(live),
        )
        .values(status="failed")
    )
    session.execute(delete(Window).where(Window.minute < int(time.time() // 60) - 2))
    old = now() - timedelta(days=14)
    session.execute(delete(Observation).where(Observation.created_at < old))
    session.execute(
        delete(Reservation).where(Reservation.created_at < old, Reservation.status == "settled")
    )
    session.execute(delete(Spend).where(Spend.updated_at < old, Spend.reserved == 0))
    session.execute(
        delete(Job).where(Job.kind == "build", Job.ended_at.is_not(None), Job.ended_at <= cutoff)
    )


def cleanup(db: Database, store: Storage) -> dict[str, int]:
    """Close access first, then purge rows, then sweep unreferenced raw content.

    Only publication and this sweep use the storage lock. A retry can recover any
    interrupted phase, including blobs created by a rolled back transaction.
    """
    with db.transaction(write=True) as session:
        _close_data(session)
    removed = 0
    with db.transaction(write=True) as session:
        ids = list(
            session.scalars(
                select(Snapshot.id).where(Snapshot.status == "deleting").with_for_update()
            )
        )
        for snapshot_id in ids:
            references = select(Run.id).where(Run.base_snapshot_id == snapshot_id)
            linked = session.scalars(
                select(Job)
                .where(or_(Job.snapshot_id == snapshot_id, Job.id.in_(references)))
                .order_by(Job.id)
                .with_for_update()
            )
            for job in linked:
                if job.status in ACTIVE:
                    finish(session, job, "cancelled")
                    session.flush()
                session.delete(job)
            session.flush()
            session.execute(delete(Snapshot).where(Snapshot.id == snapshot_id))
            removed += 1
    objects = 0
    with db.transaction(write=True) as session:
        storage_lock(session)
        used = set(session.scalars(select(SourceFile.digest).distinct()))
        for digest, _ in store.objects():
            if digest not in used:
                store.delete(digest)
                objects += 1
    return {"snapshots": removed, "objects": objects}
