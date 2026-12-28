"""Guest analysis operations. Evidence and the terminal event share one commit."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import insert, select
from sqlalchemy.orm import Session

from repomind.access import authorized, guest
from repomind.agent.intent import route
from repomind.agent.provider import ChatGenerator, Generator, default_usage
from repomind.agent.workflow import Result, analyze
from repomind.config import Settings
from repomind.errors import Problem, not_found
from repomind.ingest.content import redact
from repomind.jobs import Task, enqueue, finish, owned
from repomind.runtime import Runtime
from repomind.search.corpus import Corpus, Data
from repomind.store.schema import (
    Change,
    ClaimEvidence,
    ClaimRow,
    Conversation,
    EvidenceRow,
    Job,
    Node,
    Observation,
    Run,
    RunSource,
    TestRun,
    now,
)


def conversation(
    session: Session, owner: str, dialog_id: str, *, lock: bool = False
) -> Conversation:
    dialog = session.get(Conversation, dialog_id, with_for_update=lock, populate_existing=lock)
    if not dialog or dialog.session_id != owner:
        raise not_found()
    return dialog


def _past(session: Session, dialog: Conversation, limit: int = 5) -> list[Run]:
    statement = (
        select(Run)
        .join(Job)
        .where(
            Run.conversation_id == dialog.id,
            Job.status == "succeeded",
        )
        .order_by(Run.created_at.desc(), Run.id.desc())
        .limit(limit)
    )
    return list(reversed(list(session.scalars(statement))))


def enqueue_run(
    session: Session,
    settings: Settings,
    owner: str,
    request_id: str,
    *,
    snapshot_id: str,
    question: str,
    mode: str = "auto",
    base_snapshot_id: str | None = None,
    conversation_id: str | None = None,
    selected_node_id: str | None = None,
) -> Data:
    pairs = {
        key: authorized(session, owner, key, lock=True)
        for key in sorted({snapshot_id, base_snapshot_id or snapshot_id})
    }
    target, repo = pairs[snapshot_id]
    if base_snapshot_id and repo.id != pairs[base_snapshot_id][1].id:
        raise Problem("INCOMPATIBLE_SNAPSHOTS", "Сравнивайте версии одного проекта.", 409)
    if conversation_id:
        dialog = conversation(session, owner, conversation_id, lock=True)
        if dialog.snapshot_id != target.id:
            raise Problem("CONVERSATION_MISMATCH", "Диалог закреплён за другим снимком.", 409)
    else:
        dialog = Conversation(session_id=owner, snapshot_id=target.id, title=redact(question)[:120])
        session.add(dialog)
        session.flush()
    past = _past(session, dialog, 1)
    if selected_node_id:
        node = session.get(Node, (target.id, selected_node_id))
        choices = (past[-1].answer or {}).get("choices") if past else None
        if not node or (choices and selected_node_id not in {row["id"] for row in choices}):
            raise Problem(
                "INVALID_SYMBOL",
                "Выберите доступный символ из этого снимка.",
                field="selected_node_id",
            )
    history = [
        {
            "mode": p.effective_mode,
            "selected_node_id": p.selected_node_id or dialog.selected_node_id,
        }
        for p in past
    ]
    intent = route(question, mode, selected=selected_node_id, history=history)
    if base_snapshot_id and intent.mode != "compare":
        raise Problem(
            "UNEXPECTED_BASE",
            "Вторая версия используется только при сравнении.",
            field="base_snapshot_id",
        )
    if mode == "compare" and not base_snapshot_id:
        raise Problem(
            "BASE_REQUIRED", "Для сравнения выберите базовый снимок.", field="base_snapshot_id"
        )
    dialog.last_used_at = now()
    job = enqueue(
        session,
        kind="run",
        owner=owner,
        request_id=request_id,
        snapshot_id=target.id,
        deadline=now() + timedelta(seconds=settings.limits.run_seconds),
    )
    session.add(
        Run(
            id=job.id,
            conversation_id=dialog.id,
            snapshot_id=target.id,
            base_snapshot_id=base_snapshot_id,
            question=redact(question),
            mode=mode,
            effective_mode=intent.mode,
            # Only explicit user selections are binding. Resolve a pronoun once the
            # worker has the authorized corpus and can detect a change of subject.
            selected_node_id=selected_node_id,
            usage=default_usage(),
        )
    )
    session.flush()
    session.add_all(RunSource(run_id=job.id, snapshot_id=key) for key in pairs)
    return {"run_id": job.id, "conversation_id": dialog.id, "status": "queued"}


def _history(c: Corpus, dialog: Conversation, past: list[Run]) -> list[Data]:
    pairs = []
    for run in past:
        answer = run.answer or {}
        focus = run.selected_node_id or dialog.selected_node_id
        text = " ".join(entry["text"] for entry in answer.get("claims", []))
        if not text:
            text = answer.get("follow_up") or " ".join(answer.get("limitations", []))
        pairs.append(
            {
                "mode": run.effective_mode,
                "question": run.question[:512],
                "summary": text[:560],
                "selected_node_id": focus,
                "symbol": c.node(focus).qualname if focus in c.nodes and focus else None,
            }
        )
    return pairs


def _report(session: Session, run: Run, owner: str) -> Data | None:
    last = session.scalar(
        select(TestRun)
        .join(Job)
        .where(
            Job.session_id == owner,
            TestRun.snapshot_id == run.snapshot_id,
            Job.status.in_(("succeeded", "failed", "cancelled")),
        )
        .order_by(Job.ended_at.desc(), TestRun.id.desc())
        .limit(1)
    )
    if not last or not last.report:
        return None
    return {
        "test_run_id": last.id,
        "profile_id": last.profile_id,
        "revision": last.revision,
        **{
            k: last.report[k]
            for k in ("status", "checks", "passed", "failed", "skipped", "duration_ms")
            if k in last.report
        },
    }


def _rows(session: Session, run_id: str, result: Result) -> None:
    if evidence := result.answer["evidence"]:
        session.execute(
            insert(EvidenceRow),
            [
                {
                    "run_id": run_id,
                    **{
                        field: ev[field]
                        for field in ("snapshot_id", "id", "path", "start_line", "end_line")
                    },
                }
                for ev in evidence
            ],
        )
    if claims := result.answer["claims"]:
        session.execute(
            insert(ClaimRow),
            [
                {"run_id": run_id, "position": i, "text": claim["text"], "kind": claim["kind"]}
                for i, claim in enumerate(claims)
            ],
        )
        links = [
            {"run_id": run_id, "position": i, "evidence_id": eid}
            for i, claim in enumerate(claims)
            for eid in claim["evidence_ids"]
        ]
        if links:
            session.execute(insert(ClaimEvidence), links)
    if result.changes:
        session.execute(
            insert(Change),
            [
                {"run_id": run_id, "position": i, "data": data}
                for i, data in enumerate(result.changes)
            ],
        )


def _publish(task: Task, record: Run, result: Result, summary: str) -> None:
    owner = task.lease.session_id
    assert owner
    with task.db.transaction(write=True) as session:
        guest(session, owner, lock=True)
        for key in sorted({record.snapshot_id, record.base_snapshot_id or record.snapshot_id}):
            authorized(session, owner, key, lock=True)
        dialog = conversation(session, owner, record.conversation_id, lock=True)
        job = owned(session, task.lease)
        run = session.get(Run, record.id)
        if not run or run.answer:
            raise not_found()
        _rows(session, run.id, result)
        run.answer = result.answer
        run.effective_mode = result.mode
        run.selected_node_id = result.selected
        run.usage = result.usage
        run.audit = result.audit
        run.versions = result.versions
        dialog.last_used_at = now()
        dialog.summary = summary
        if result.selected:
            dialog.selected_node_id = result.selected
        session.add(
            Observation(
                operation="analysis",
                stage=result.mode,
                result=result.answer["status"],
                duration_ms=result.usage["duration_ms"],
                counters={
                    **{k: v for k, v in result.usage.items() if isinstance(v, int)},
                    "searches": len(result.audit["retrieval"]),
                    "empty": sum(not q["ranked"] for q in result.audit["retrieval"]),
                },
            )
        )
        session.flush()
        job = owned(session, task.lease)
        job.last_stage = "validate"
        job.stage = "publish"
        job.counters = {
            **job.counters,
            "claims": len(result.answer["claims"]),
            "tools": result.usage["tools"],
        }
        finish(session, job, "succeeded", result_id=run.id)


def execute_run(task: Task, runtime: Runtime, *, generator: Generator | None = None) -> None:
    lease = task.lease
    owner = lease.session_id
    assert owner and lease.snapshot_id
    task.progress("context")
    with task.db.transaction() as session:
        run = session.get(Run, lease.id)
        if not run or run.snapshot_id != lease.snapshot_id:
            raise not_found()
        dialog = conversation(session, owner, run.conversation_id)
        past = _past(session, dialog)
        report = _report(session, run, owner)
    # A previous answer may have used another revision, including in its summary.
    for prior in {item.base_snapshot_id for item in past}:
        if prior and prior != run.base_snapshot_id:
            runtime.authorize(owner, prior)
    engine = runtime.search(owner, run.snapshot_id)
    base = runtime.corpus(owner, run.base_snapshot_id) if run.base_snapshot_id else None
    history = _history(engine.corpus, dialog, past)
    summary = dialog.summary
    if len(history) > 4:
        oldest = history.pop(0)
        if oldest["symbol"]:
            summary = (summary + " " + oldest["mode"] + " " + oldest["symbol"])[-400:].strip()
    usage = default_usage()
    task.usage = usage
    if not generator and runtime.settings.generator in {"local", "remote"}:
        generator = ChatGenerator(
            runtime.settings, usage, db=task.db, lease=lease, remaining=task.remaining
        )
    result = analyze(
        engine,
        run.question,
        mode=run.mode,
        base=base,
        selected=run.selected_node_id,
        history=history,
        summary=summary,
        generator=generator,
        usage=usage,
        github=runtime.github_for(task),
        check=task.check,
        on_event=lambda kind, stage, data: task.event(kind, stage, **data),
        report=report,
    )
    task.check()
    _publish(task, run, result, summary)
