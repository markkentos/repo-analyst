"""The worker sends a revision and time allowance only. The runner receives no job state."""

from __future__ import annotations

import json
import ssl
import time
from collections.abc import Callable

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from repomind.access import authorized, guest
from repomind.config import Settings
from repomind.errors import Problem, not_found
from repomind.jobs import Task, finish, owned
from repomind.runner.profiles import (
    Data,
    Profile,
    canonical,
    checksum,
    forbidden,
    profile_file,
    profiles,
)
from repomind.runner.reports import Output, empty, summarize
from repomind.runtime import Runtime
from repomind.store.schema import SourceFile, TestRun


def available(
    session: Session, settings: Settings, owner: str, snapshot_id: str
) -> dict[str, Profile]:
    snap, repo = authorized(session, owner, snapshot_id)
    if not settings.runner_url or not settings.runner_token or not snap.pinned or snap.scope:
        return {}
    candidates = [
        p
        for p in profiles(settings.profiles_path).values()
        if repo.external_id == p.github_id
        and repo.name.casefold() == p.repo.casefold()
        and snap.sha == p.sha
        and snap.scope == p.scope
    ]
    if not candidates:
        return {}
    files = session.execute(
        select(SourceFile.path, SourceFile.digest).where(SourceFile.snapshot_id == snap.id)
    )
    digest = checksum(canonical({path: sha for path, sha in files if profile_file(path)}))
    return {p.profile_id: p for p in candidates if p.indexed_digest == digest}


def permitted(
    session: Session, settings: Settings, owner: str, snapshot_id: str, profile_id: str
) -> Profile:
    item = available(session, settings, owner, snapshot_id).get(profile_id)
    if not item:
        raise forbidden()
    return item


class RunnerClient:
    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None):
        self.settings = settings
        self.transport = transport

    def execute(
        self, profile: Profile, check: Callable[[], None], remaining: Callable[[], float]
    ) -> Data:
        settings = self.settings
        if not settings.runner_url or not settings.runner_token:
            raise forbidden()
        now = time.monotonic()
        result = None

        def elapsed() -> int:
            return round((time.monotonic() - now) * 1000)

        check()
        if remaining() < 2:
            return empty("timed_out")
        try:
            context = ssl.create_default_context(cafile=settings.runner_ca)
            with (
                httpx.Client(
                    transport=self.transport,
                    follow_redirects=False,
                    verify=context,
                    trust_env=False,
                    timeout=httpx.Timeout(5.0, connect=3),
                ) as client,
                client.stream(
                    "POST",
                    settings.runner_url.rstrip("/") + "/v1/execute",
                    headers={"Authorization": "Bearer " + settings.runner_token.get_secret_value()},
                    json={
                        "profile_id": profile.profile_id,
                        "revision": profile.revision,
                        "seconds": min(profile.limits.wall_seconds - 2, max(0.1, remaining() - 2)),
                    },
                ) as response,
            ):
                if response.status_code != 200:
                    return empty("infra_error", elapsed())
                size = 0
                pending = bytearray()
                for part in response.iter_bytes():
                    size += len(part)
                    if size > 128 * 1024:
                        return empty("infra_error", elapsed())
                    check()
                    pending.extend(part)
                    while b"\n" in pending:
                        line, _, pending = pending.partition(b"\n")
                        row = json.loads(line)
                        if result is not None:
                            return empty("infra_error", elapsed())
                        if row == {"active": True}:
                            continue
                        if not isinstance(row, dict) or row.get("revision") != profile.revision:
                            return empty("infra_error", elapsed())
                        if row.get("status") in {"timed_out", "infra_error", "cancelled"}:
                            result = empty(row["status"], elapsed())
                        else:
                            result = summarize(profile, Output.model_validate(row.get("output")))
            if pending or result is None:
                return empty("infra_error", elapsed())
            return result
        except (ValueError, TypeError, KeyError, OSError, httpx.HTTPError, RecursionError):
            return empty("infra_error", elapsed())


def execute_test(task: Task, runtime: Runtime, client: RunnerClient | None = None) -> None:
    lease = task.lease
    owner = lease.session_id
    snap = lease.snapshot_id
    assert snap and owner
    runtime.authorize(owner, snap)
    with task.db.transaction() as session:
        record = session.scalar(select(TestRun).where(TestRun.job_id == lease.id))
        if not record or record.snapshot_id != snap:
            raise not_found()
        profile = permitted(session, runtime.settings, owner, snap, record.profile_id)
        if profile.revision != record.revision:
            raise forbidden()
    task.progress("isolate", {"total": len(profile.tests), "done": 0})
    try:
        report = (client or RunnerClient(runtime.settings)).execute(
            profile, task.check, task.remaining
        )
    except Problem as exc:
        if exc.code != "TIMEOUT":
            raise
        report = empty("timed_out", 60000)
    with task.db.transaction(write=True) as session:
        guest(session, owner, lock=True)
        authorized(session, owner, snap, lock=True)
        job = owned(session, lease, allow_timeout=True)
        saved = session.get(TestRun, record.id)
        if not saved:
            raise not_found()
        if task.remaining() <= 0:
            report = empty("timed_out", 60000)
        if (
            permitted(session, runtime.settings, owner, snap, record.profile_id).revision
            != record.revision
        ):
            raise forbidden()
        saved.report = report
        job.counters = {
            **job.counters,
            "done": report["collected"],
            "test_status": report["status"],
        }
        job.stage = "report"
        job.last_stage = "report"
        finish(session, job, "succeeded", result_id=record.id)
