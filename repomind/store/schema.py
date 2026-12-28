"""Relational invariants shared by API, workers and offline evaluation."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import Any, ClassVar

import numpy as np
from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from repomind.config import EMBED_DIM

type Data = dict[str, Any]


def now() -> datetime:
    return datetime.now(UTC)


def uid() -> str:
    return secrets.token_urlsafe(18)


class UTCDate(TypeDecorator[datetime]):
    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("An aware timestamp is required")
        return value.astimezone(UTC) if value else None

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


class LocalVector(TypeDecorator[Any]):
    impl = LargeBinary
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> bytes:
        vector = np.asarray(value, dtype="<f4")
        if vector.shape != (EMBED_DIM,):
            raise ValueError("Vector dimension mismatch")
        return bytes(vector.tobytes())

    def process_result_value(self, value: Any, dialect: Dialect) -> Any:
        return np.frombuffer(value, dtype="<f4")


class Base(DeclarativeBase):
    type_annotation_map: ClassVar[dict[Any, Any]] = {
        datetime: UTCDate(),
        dict[str, Any]: JSON,
        str: Text,
    }


class Created:
    created_at: Mapped[datetime] = mapped_column(default=now)


class Activity(Created):
    updated_at: Mapped[datetime] = mapped_column(default=now, onupdate=now)
    last_used_at: Mapped[datetime] = mapped_column(default=now, index=True)


class Guest(Activity, Base):
    __tablename__ = "sessions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    role: Mapped[str] = mapped_column(default="guest")
    expires_at: Mapped[datetime] = mapped_column(index=True)
    revoked_at: Mapped[datetime | None]
    imports: Mapped[int] = mapped_column(default=0)
    runs: Mapped[int] = mapped_column(default=0)
    tests: Mapped[int] = mapped_column(default=0)


class Repository(Base):
    __tablename__ = "repositories"
    id: Mapped[str] = mapped_column(primary_key=True, default=uid)
    provider: Mapped[str] = mapped_column(default="github")
    external_id: Mapped[int] = mapped_column(BigInteger)
    name: Mapped[str]
    checked_at: Mapped[datetime] = mapped_column(default=now)
    accessible: Mapped[bool] = mapped_column(default=True)
    __table_args__ = (UniqueConstraint("provider", "external_id"),)


_ACTIVE_SNAPSHOT = text("status IN ('building','ready','partial')")


class Snapshot(Activity, Base):
    __tablename__ = "snapshots"
    id: Mapped[str] = mapped_column(primary_key=True, default=uid)
    repo_id: Mapped[str] = mapped_column(ForeignKey("repositories.id"))
    sha: Mapped[str] = mapped_column(String(40))
    scope: Mapped[str] = mapped_column(default="")
    index_version: Mapped[str]
    status: Mapped[str] = mapped_column(default="building")
    pinned: Mapped[bool] = mapped_column(default=False)
    tag: Mapped[str | None]
    manifest: Mapped[dict[str, Any]] = mapped_column(default=dict)
    __table_args__ = (
        CheckConstraint("length(sha)=40"),
        CheckConstraint("status IN ('building','ready','partial','failed','deleting')"),
        Index(
            "uq_snapshot_active",
            "repo_id",
            "sha",
            "scope",
            "index_version",
            unique=True,
            postgresql_where=_ACTIVE_SNAPSHOT,
            sqlite_where=_ACTIVE_SNAPSHOT,
        ),
    )


class Access(Base):
    __tablename__ = "snapshot_access"
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True
    )
    snapshot_id: Mapped[str] = mapped_column(
        ForeignKey("snapshots.id", ondelete="CASCADE"), primary_key=True
    )
    last_used_at: Mapped[datetime] = mapped_column(default=now, index=True)
    imported: Mapped[bool] = mapped_column(default=False)


class SourceFile(Base):
    __tablename__ = "files"
    snapshot_id: Mapped[str] = mapped_column(
        ForeignKey("snapshots.id", ondelete="CASCADE"), primary_key=True
    )
    path: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str]
    digest: Mapped[str] = mapped_column(String(64), index=True)
    language: Mapped[str]
    role: Mapped[str]
    encoding: Mapped[str]
    line_count: Mapped[int]
    status: Mapped[str]
    reason: Mapped[str | None]
    analysis: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    __table_args__ = (UniqueConstraint("snapshot_id", "id"), CheckConstraint("line_count>0"))


class BelongsToFile:
    snapshot_id: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    path: Mapped[str]
    start_line: Mapped[int]
    end_line: Mapped[int]


def _source_constraints() -> tuple[ForeignKeyConstraint, CheckConstraint]:
    return (
        ForeignKeyConstraint(
            ["snapshot_id", "path"], ["files.snapshot_id", "files.path"], ondelete="CASCADE"
        ),
        CheckConstraint("start_line >= 1 AND end_line >= start_line"),
    )


def _node_key(column: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["snapshot_id", column],
        ["nodes.snapshot_id", "nodes.id"],
        ondelete="CASCADE",
        deferrable=True,
        initially="DEFERRED",
    )


class Node(BelongsToFile, Base):
    __tablename__ = "nodes"
    parent_id: Mapped[str | None]
    name: Mapped[str]
    qualname: Mapped[str]
    kind: Mapped[str]
    signature: Mapped[str]
    doc: Mapped[str]
    decorators: Mapped[list[str]] = mapped_column(JSON)
    meta: Mapped[dict[str, Any]]
    __table_args__ = (
        *_source_constraints(),
        _node_key("parent_id"),
        Index("ix_node_name", "snapshot_id", "name"),
        Index("ix_node_qualname", "snapshot_id", "qualname"),
        Index("ix_node_file", "snapshot_id", "path", "start_line"),
    )


class EdgeRow(BelongsToFile, Base):
    __tablename__ = "edges"
    source: Mapped[str]
    target: Mapped[str]
    type: Mapped[str]
    method: Mapped[str]
    resolution: Mapped[str]
    expression: Mapped[str]
    guards: Mapped[list[Data]] = mapped_column(JSON)
    __table_args__ = (
        *_source_constraints(),
        _node_key("source"),
        _node_key("target"),
        CheckConstraint("resolution IN ('resolved','candidate')"),
        Index("ix_edge_out", "snapshot_id", "source", "type"),
        Index("ix_edge_in", "snapshot_id", "target", "type"),
    )


class Unresolved(BelongsToFile, Base):
    __tablename__ = "unresolved_refs"
    source: Mapped[str]
    type: Mapped[str]
    expression: Mapped[str]
    reason: Mapped[str]
    guards: Mapped[list[Data]] = mapped_column(JSON)
    __table_args__ = (
        *_source_constraints(),
        _node_key("source"),
        Index("ix_ref_out", "snapshot_id", "source"),
    )


class Chunk(BelongsToFile, Base):
    __tablename__ = "chunks"
    node_id: Mapped[str | None]
    symbol: Mapped[str]
    kind: Mapped[str]
    role: Mapped[str]
    header: Mapped[str]
    body: Mapped[str]
    token_count: Mapped[int]
    input_hash: Mapped[str] = mapped_column(String(64))
    lexical: Mapped[str]
    clipped: Mapped[bool]
    __table_args__ = (
        *_source_constraints(),
        _node_key("node_id"),
        Index("ix_chunk_node", "snapshot_id", "node_id"),
        Index("ix_chunk_path", "snapshot_id", "path", "start_line"),
        CheckConstraint("token_count BETWEEN 1 AND 800"),
    )


class Embedding(Base):
    __tablename__ = "embeddings"
    snapshot_id: Mapped[str] = mapped_column(primary_key=True)
    chunk_id: Mapped[str] = mapped_column(primary_key=True)
    model: Mapped[str]
    input_hash: Mapped[str] = mapped_column(String(64))
    vector: Mapped[Any] = mapped_column(Vector(EMBED_DIM).with_variant(LocalVector(), "sqlite"))
    __table_args__ = (
        ForeignKeyConstraint(
            ["snapshot_id", "chunk_id"], ["chunks.snapshot_id", "chunks.id"], ondelete="CASCADE"
        ),
        Index("ix_embedding_reuse", "model", "input_hash"),
    )


class Conversation(Activity, Base):
    __tablename__ = "conversations"
    id: Mapped[str] = mapped_column(primary_key=True, default=uid)
    session_id: Mapped[str] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"))
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("snapshots.id", ondelete="CASCADE"))
    title: Mapped[str]
    selected_node_id: Mapped[str | None]
    summary: Mapped[str] = mapped_column(default="")
    __table_args__ = (Index("ix_conversation_owner", "session_id", "created_at"),)


class Job(Created, Base):
    __tablename__ = "jobs"
    id: Mapped[str] = mapped_column(primary_key=True, default=uid)
    session_id: Mapped[str | None] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"))
    snapshot_id: Mapped[str | None] = mapped_column(
        ForeignKey("snapshots.id", ondelete="SET NULL"), index=True
    )
    request_id: Mapped[str]
    traceparent: Mapped[str | None]
    kind: Mapped[str]
    payload: Mapped[dict[str, Any]] = mapped_column(default=dict)
    status: Mapped[str] = mapped_column(default="queued")
    stage: Mapped[str] = mapped_column(default="queued")
    last_stage: Mapped[str | None]
    counters: Mapped[dict[str, Any]] = mapped_column(default=dict)
    error: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    result_id: Mapped[str | None]
    waiting_for: Mapped[str | None] = mapped_column(index=True)
    event_seq: Mapped[int] = mapped_column(default=0)
    lease_until: Mapped[datetime | None]
    generation: Mapped[int] = mapped_column(default=0)
    deadline: Mapped[datetime]
    started_at: Mapped[datetime | None]
    ended_at: Mapped[datetime | None]
    __table_args__ = (
        CheckConstraint("status IN ('queued','running','succeeded','failed','cancelled')"),
        CheckConstraint("kind IN ('import','build','run','test')"),
        Index("ix_queue", "status", "lease_until", "created_at"),
        Index("ix_job_user", "session_id", "status", "kind"),
    )


class Event(Created, Base):
    __tablename__ = "events"
    job_id: Mapped[str] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True)
    seq: Mapped[int] = mapped_column(primary_key=True)
    type: Mapped[str]
    data: Mapped[dict[str, Any]]


class Idempotency(Base):
    __tablename__ = "idempotency"
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True
    )
    route: Mapped[str] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(primary_key=True)
    body_hash: Mapped[str]
    response: Mapped[dict[str, Any]]


class Run(Created, Base):
    __tablename__ = "runs"
    id: Mapped[str] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("snapshots.id", ondelete="CASCADE"))
    base_snapshot_id: Mapped[str | None] = mapped_column(
        ForeignKey("snapshots.id", ondelete="CASCADE"), index=True
    )
    question: Mapped[str]
    mode: Mapped[str]
    effective_mode: Mapped[str]
    selected_node_id: Mapped[str | None]
    usage: Mapped[dict[str, Any]] = mapped_column(default=dict)
    versions: Mapped[dict[str, Any]] = mapped_column(default=dict)
    audit: Mapped[dict[str, Any]] = mapped_column(default=dict)
    answer: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    __table_args__ = (Index("ix_run_history", "conversation_id", "created_at"),)


class Change(Created, Base):
    __tablename__ = "changes"
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True)
    position: Mapped[int] = mapped_column(primary_key=True)
    data: Mapped[dict[str, Any]]


class RunSource(Base):
    __tablename__ = "run_snapshots"
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True)
    snapshot_id: Mapped[str] = mapped_column(
        ForeignKey("snapshots.id", ondelete="CASCADE"), primary_key=True
    )


class EvidenceRow(Base):
    __tablename__ = "evidence"
    run_id: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    snapshot_id: Mapped[str]
    path: Mapped[str]
    start_line: Mapped[int]
    end_line: Mapped[int]
    __table_args__ = (
        ForeignKeyConstraint(
            ["run_id", "snapshot_id"],
            ["run_snapshots.run_id", "run_snapshots.snapshot_id"],
            ondelete="CASCADE",
        ),
        *_source_constraints(),
    )


class ClaimRow(Base):
    __tablename__ = "claims"
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True)
    position: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str]
    text: Mapped[str]


class ClaimEvidence(Base):
    __tablename__ = "claim_evidence"
    run_id: Mapped[str] = mapped_column(primary_key=True)
    position: Mapped[int] = mapped_column(primary_key=True)
    evidence_id: Mapped[str] = mapped_column(primary_key=True)
    __table_args__ = (
        ForeignKeyConstraint(
            ["run_id", "position"], ["claims.run_id", "claims.position"], ondelete="CASCADE"
        ),
        ForeignKeyConstraint(
            ["run_id", "evidence_id"], ["evidence.run_id", "evidence.id"], ondelete="CASCADE"
        ),
    )


class Feedback(Created, Base):
    __tablename__ = "feedback"
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True
    )
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True)
    rating: Mapped[str]
    comment: Mapped[str | None]
    reason: Mapped[str | None]
    evidence_id: Mapped[str | None]
    updated_at: Mapped[datetime] = mapped_column(default=now, onupdate=now)


class TestRun(Created, Base):
    __tablename__ = "test_runs"
    id: Mapped[str] = mapped_column(primary_key=True, default=uid)
    job_id: Mapped[str] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), unique=True)
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("snapshots.id", ondelete="CASCADE"))
    profile_id: Mapped[str]
    revision: Mapped[str]
    report: Mapped[dict[str, Any] | None] = mapped_column(JSON)


class Window(Base):
    __tablename__ = "rate_windows"
    key: Mapped[str] = mapped_column(primary_key=True)
    minute: Mapped[int] = mapped_column(primary_key=True)
    count: Mapped[int]


class Spend(Base):
    __tablename__ = "spend"
    key: Mapped[str] = mapped_column(primary_key=True)
    reserved: Mapped[int] = mapped_column(BigInteger, default=0)
    charged: Mapped[int] = mapped_column(BigInteger, default=0)
    updated_at: Mapped[datetime] = mapped_column(default=now, onupdate=now)


class Reservation(Created, Base):
    __tablename__ = "reservations"
    id: Mapped[str] = mapped_column(primary_key=True, default=uid)
    operation: Mapped[str] = mapped_column(index=True)
    keys: Mapped[list[str]] = mapped_column(JSON)
    status: Mapped[str]
    amount: Mapped[int] = mapped_column(BigInteger)
    actual: Mapped[int | None] = mapped_column(BigInteger)


class Observation(Created, Base):
    __tablename__ = "observations"
    id: Mapped[str] = mapped_column(primary_key=True, default=uid)
    operation: Mapped[str]
    stage: Mapped[str]
    result: Mapped[str]
    duration_ms: Mapped[float] = mapped_column(Float)
    counters: Mapped[dict[str, Any]] = mapped_column(default=dict)
    __table_args__ = (Index("ix_observation_time", "created_at", "operation"),)
