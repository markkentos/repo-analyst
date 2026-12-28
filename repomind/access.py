"""Guest sessions, snapshot entitlements and public visibility checks."""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from sqlalchemy import ColumnElement, select, text, update
from sqlalchemy.orm import Session

from repomind.config import Settings
from repomind.errors import Problem, expired, not_found
from repomind.ingest.github import GitHub, unavailable
from repomind.jobs import ACTIVE, cancel, cancel_dependents
from repomind.store.db import Database
from repomind.store.index import PUBLISHED
from repomind.store.schema import Access, Guest, Idempotency, Job, Repository, Snapshot, now

DAY = timedelta(hours=24)
PUBLIC_TTL = timedelta(minutes=15)
COOKIE = "repomind"
type Data = dict[str, Any]


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def csrf(token: str) -> str:
    return digest("csrf:" + token)


def issue(session: Session) -> tuple[Guest, str]:
    token = secrets.token_urlsafe(32)
    user = Guest(id=digest(token), role="guest", expires_at=now() + DAY)
    session.add(user)
    session.flush()
    return user, token


def guest(session: Session, owner: str, *, lock: bool = False) -> Guest:
    user = session.get(Guest, owner, with_for_update=lock, populate_existing=lock)
    if not user or user.expires_at <= now() or user.revoked_at is not None:
        raise expired()
    return user


def revoke(session: Session, user: Guest) -> None:
    user.revoked_at = now()
    active = session.scalars(
        select(Job)
        .where(Job.session_id == user.id, Job.status.in_(ACTIVE))
        .order_by(Job.id)
        .with_for_update()
    )
    for job in active:
        cancel(session, job)


def rate_limit(session: Session, settings: Settings, address: str) -> None:
    minute = int(time.time() // 60)
    limits = settings.limits
    for key, cap in (
        ("service", limits.service_per_minute),
        (digest(str(minute) + address), limits.requests_per_minute),
    ):
        total = session.scalar(
            text(
                "INSERT INTO rate_windows (key, minute, count) VALUES (:key, :minute, 1) "
                "ON CONFLICT(key, minute) DO UPDATE SET count = rate_windows.count + 1 RETURNING count"
            ),
            {"key": key, "minute": minute},
        )
        if total is not None and total > cap:
            raise Problem(
                "RATE_LIMITED",
                "Слишком много запросов. Повторите через минуту.",
                429,
                retry_after=60 - int(time.time()) % 60,
            )


def quota(settings: Settings, user: Guest) -> Data:
    return {
        name: {
            "limit": getattr(settings.limits, name),
            "used": getattr(user, name),
            "remaining": max(0, getattr(settings.limits, name) - getattr(user, name)),
        }
        for name in ("imports", "runs", "tests")
    }


def _duplicate(session: Session, owner: str, route: str, key: str, fingerprint: str) -> Data | None:
    record = session.get(Idempotency, (owner, route, digest(key)))
    if not record:
        return None
    if record.body_hash != fingerprint:
        raise Problem("IDEMPOTENCY_CONFLICT", "Ключ уже использован для другого запроса.", 409)
    return record.response


def once(
    db: Database,
    owner: str,
    route: str,
    key: str,
    body: Data,
    kind: str,
    create: Callable[[Session], Data],
    *,
    preflight: Callable[[], None] | None = None,
) -> Data:
    """One linearization point for duplicates, concurrency limits, accounting and enqueue."""
    if not key.strip() or len(key) > 200:
        raise Problem("INVALID_IDEMPOTENCY_KEY", "Укажите Idempotency-Key длиной до 200 символов.")
    fingerprint = digest(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    )
    if preflight:
        with db.transaction() as session:
            guest(session, owner)
            if previous := _duplicate(session, owner, route, key, fingerprint):
                return previous
        # Visibility may require network access. Recheck the key under the owner lock below.
        preflight()
    with db.transaction(write=True) as session:
        user = guest(session, owner, lock=True)
        if previous := _duplicate(session, owner, route, key, fingerprint):
            return previous
        category = {"import": "imports", "run": "runs", "test": "tests"}[kind]
        if getattr(user, category) >= getattr(db.settings.limits, category):
            raise Problem(
                "QUOTA_EXHAUSTED",
                "Лимит этой сессии исчерпан. История остаётся доступной.",
                429,
                details=quota(db.settings, user),
                retry_after=max(1, int((user.expires_at - now()).total_seconds())),
            )
        if kind in {"import", "run"}:
            busy = session.scalar(
                select(Job.id).where(
                    Job.session_id == owner, Job.kind == kind, Job.status.in_(ACTIVE)
                )
            )
            if busy:
                raise Problem(
                    "OPERATION_ACTIVE",
                    "Уже выполняется импорт." if kind == "import" else "Уже готовится ответ.",
                    409,
                    details={"job_id": busy, "kind": kind},
                )
        response = create(session)
        setattr(user, category, getattr(user, category) + 1)
        user.last_used_at = now()
        session.add(
            Idempotency(
                session_id=owner,
                route=route,
                key=digest(key),
                body_hash=fingerprint,
                response=response,
            )
        )
        return response


def deny_repository(session: Session, repo_id: str) -> None:
    repo = session.get(Repository, repo_id, with_for_update=True)
    if not repo:
        return
    repo.accessible = False
    repo.checked_at = now()
    affected = list(
        session.scalars(
            update(Snapshot)
            .where(Snapshot.repo_id == repo.id)
            .values(pinned=False, status="deleting")
            .returning(Snapshot.id)
        )
    )
    cancel_dependents(session, affected)


def authorized(
    session: Session, owner: str, snapshot_id: str, *, lock: bool = False
) -> tuple[Snapshot, Repository]:
    snapshot = session.get(Snapshot, snapshot_id, with_for_update=lock, populate_existing=lock)
    if (
        not snapshot
        or snapshot.status not in PUBLISHED
        or (not snapshot.pinned and session.get(Access, (owner, snapshot_id)) is None)
    ):
        raise not_found()
    repo = session.get(Repository, snapshot.repo_id)
    if not repo or not repo.accessible:
        raise not_found()
    return snapshot, repo


def visibility_error(delay: int | None = None) -> Problem:
    return Problem(
        "GITHUB_UNAVAILABLE",
        "Не удалось подтвердить публичность проекта. Просмотр приостановлен.",
        503,
        retry_after=delay,
        details={"access": "unverified"},
    )


class AccessGate:
    def __init__(self, db: Database, github: Callable[[], GitHub] | None = None):
        self.db = db
        self.github = github or (lambda: GitHub(db.settings, deadline=time.monotonic() + 10))

    def refresh(self, repo: Repository) -> None:
        try:
            project = self.github().project(repo.name)
            if project.id != repo.external_id:
                raise unavailable()
        except Problem as exc:
            if exc.code == "REPOSITORY_UNAVAILABLE":
                with self.db.transaction(write=True) as session:
                    deny_repository(session, repo.id)
                raise not_found() from None
            raise visibility_error(exc.retry_after) from None
        with self.db.transaction(write=True) as session:
            stored = session.get(Repository, repo.id, with_for_update=True)
            if not stored or not stored.accessible:
                raise not_found()
            stored.name = project.name
            stored.checked_at = now()

    def open(self, owner: str, snapshot_id: str) -> tuple[Snapshot, Repository]:
        """Do not hold a DB lock during GitHub I/O. Recheck after the request."""
        with self.db.transaction() as session:
            guest(session, owner)
            snap, repo = authorized(session, owner, snapshot_id)
            grant = session.get(Access, (owner, snapshot_id))
            stale = repo.checked_at <= now() - PUBLIC_TTL
            new = grant is None
            if (
                not new
                and not stale
                and snap.last_used_at > now() - timedelta(seconds=30)
                and grant
                and grant.last_used_at > now() - timedelta(seconds=30)
            ):
                return snap, repo
        if new or stale:
            self.refresh(repo)
        with self.db.transaction(write=True) as session:
            guest(session, owner, lock=True)
            snap, repo = authorized(session, owner, snapshot_id, lock=True)
            if repo.checked_at <= now() - PUBLIC_TTL:
                raise visibility_error()
            snap.last_used_at = now()
            grant = session.get(Access, (owner, snapshot_id))
            if not grant:
                session.add(Access(session_id=owner, snapshot_id=snapshot_id))
            else:
                grant.last_used_at = now()
            return snap, repo

    def available(
        self, owner: str, *, pinned_only: bool = False
    ) -> list[tuple[Snapshot, Repository]]:
        with self.db.transaction() as session:
            guest(session, owner)
            visibility: ColumnElement[bool] = Snapshot.pinned.is_(True)
            if not pinned_only:
                visibility = visibility | Snapshot.id.in_(
                    select(Access.snapshot_id).where(Access.session_id == owner)
                )
            statement = (
                select(Snapshot, Repository)
                .join(Repository)
                .where(visibility, Snapshot.status.in_(PUBLISHED), Repository.accessible.is_(True))
                .order_by(Snapshot.created_at.desc(), Snapshot.id)
            )
            pairs = [(s, r) for s, r in session.execute(statement)]
        for repo in {r.id: r for _, r in pairs if r.checked_at <= now() - PUBLIC_TTL}.values():
            try:
                self.refresh(repo)
            except Problem as problem:
                if problem.status != 404:
                    raise
        with self.db.transaction() as session:
            guest(session, owner)
            current = [(s, r) for s, r in session.execute(statement)]
            if any(r.checked_at <= now() - PUBLIC_TTL for _, r in current):
                raise visibility_error()
            return current
