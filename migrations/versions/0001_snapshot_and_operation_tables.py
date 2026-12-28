"""snapshot and operation tables"""

from alembic import op
import sqlalchemy as sa
from pgvector.sqlalchemy import Vector

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.create_table(
        "observations",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("operation", sa.Text(), nullable=False),
        sa.Column("stage", sa.Text(), nullable=False),
        sa.Column("result", sa.Text(), nullable=False),
        sa.Column("duration_ms", sa.Float(), nullable=False),
        sa.Column("counters", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_observation_time", "observations", ["created_at", "operation"], unique=False
    )
    op.create_table(
        "rate_windows",
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("minute", sa.Integer(), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("key", "minute"),
    )
    op.create_table(
        "repositories",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("external_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accessible", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider", "external_id"),
    )
    op.create_table(
        "reservations",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("operation", sa.Text(), nullable=False),
        sa.Column("keys", sa.JSON(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("actual", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_reservations_operation"), "reservations", ["operation"], unique=False)
    op.create_table(
        "sessions",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("imports", sa.Integer(), nullable=False),
        sa.Column("runs", sa.Integer(), nullable=False),
        sa.Column("tests", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_sessions_expires_at"), "sessions", ["expires_at"], unique=False)
    op.create_index(op.f("ix_sessions_last_used_at"), "sessions", ["last_used_at"], unique=False)
    op.create_table(
        "spend",
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("reserved", sa.BigInteger(), nullable=False),
        sa.Column("charged", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("key"),
    )
    op.create_table(
        "idempotency",
        sa.Column("session_id", sa.String(length=64), nullable=False),
        sa.Column("route", sa.Text(), nullable=False),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("body_hash", sa.Text(), nullable=False),
        sa.Column("response", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["session_id"], ["sessions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("session_id", "route", "key"),
    )
    op.create_table(
        "snapshots",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("repo_id", sa.Text(), nullable=False),
        sa.Column("sha", sa.String(length=40), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("index_version", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("pinned", sa.Boolean(), nullable=False),
        sa.Column("tag", sa.Text(), nullable=True),
        sa.Column("manifest", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("status IN ('building','ready','partial','failed','deleting')"),
        sa.CheckConstraint("length(sha)=40"),
        sa.ForeignKeyConstraint(
            ["repo_id"],
            ["repositories.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_snapshots_last_used_at"), "snapshots", ["last_used_at"], unique=False)
    op.create_index(
        "uq_snapshot_active",
        "snapshots",
        ["repo_id", "sha", "scope", "index_version"],
        unique=True,
        postgresql_where=sa.text("status IN ('building','ready','partial')"),
        sqlite_where=sa.text("status IN ('building','ready','partial')"),
    )
    op.create_table(
        "conversations",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("session_id", sa.String(length=64), nullable=False),
        sa.Column("snapshot_id", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("selected_node_id", sa.Text(), nullable=True),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["session_id"], ["sessions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["snapshot_id"], ["snapshots.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_conversation_owner", "conversations", ["session_id", "created_at"], unique=False
    )
    op.create_index(
        op.f("ix_conversations_last_used_at"), "conversations", ["last_used_at"], unique=False
    )
    op.create_table(
        "files",
        sa.Column("snapshot_id", sa.Text(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("digest", sa.String(length=64), nullable=False),
        sa.Column("language", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("encoding", sa.Text(), nullable=False),
        sa.Column("line_count", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("analysis", sa.JSON(), nullable=True),
        sa.CheckConstraint("line_count>0"),
        sa.ForeignKeyConstraint(["snapshot_id"], ["snapshots.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("snapshot_id", "path"),
        sa.UniqueConstraint("snapshot_id", "id"),
    )
    op.create_index(op.f("ix_files_digest"), "files", ["digest"], unique=False)
    op.create_table(
        "jobs",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("session_id", sa.String(length=64), nullable=True),
        sa.Column("snapshot_id", sa.Text(), nullable=True),
        sa.Column("request_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("stage", sa.Text(), nullable=False),
        sa.Column("last_stage", sa.Text(), nullable=True),
        sa.Column("counters", sa.JSON(), nullable=False),
        sa.Column("error", sa.JSON(), nullable=True),
        sa.Column("result_id", sa.Text(), nullable=True),
        sa.Column("waiting_for", sa.Text(), nullable=True),
        sa.Column("event_seq", sa.Integer(), nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("kind IN ('import','build','run','test')"),
        sa.CheckConstraint("status IN ('queued','running','succeeded','failed','cancelled')"),
        sa.ForeignKeyConstraint(["session_id"], ["sessions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["snapshot_id"], ["snapshots.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_job_user", "jobs", ["session_id", "status", "kind"], unique=False)
    op.create_index(op.f("ix_jobs_snapshot_id"), "jobs", ["snapshot_id"], unique=False)
    op.create_index(op.f("ix_jobs_waiting_for"), "jobs", ["waiting_for"], unique=False)
    op.create_index("ix_queue", "jobs", ["status", "lease_until", "created_at"], unique=False)
    op.create_table(
        "snapshot_access",
        sa.Column("session_id", sa.String(length=64), nullable=False),
        sa.Column("snapshot_id", sa.Text(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("imported", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(["session_id"], ["sessions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["snapshot_id"], ["snapshots.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("session_id", "snapshot_id"),
    )
    op.create_index(
        op.f("ix_snapshot_access_last_used_at"), "snapshot_access", ["last_used_at"], unique=False
    )
    op.create_table(
        "events",
        sa.Column("job_id", sa.Text(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("job_id", "seq"),
    )
    op.create_table(
        "nodes",
        sa.Column("parent_id", sa.Text(), nullable=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("qualname", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("signature", sa.Text(), nullable=False),
        sa.Column("doc", sa.Text(), nullable=False),
        sa.Column("decorators", sa.JSON(), nullable=False),
        sa.Column("meta", sa.JSON(), nullable=False),
        sa.Column("snapshot_id", sa.Text(), nullable=False),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.CheckConstraint("start_line >= 1 AND end_line >= start_line"),
        sa.ForeignKeyConstraint(
            ["snapshot_id", "parent_id"],
            ["nodes.snapshot_id", "nodes.id"],
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.ForeignKeyConstraint(
            ["snapshot_id", "path"], ["files.snapshot_id", "files.path"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("snapshot_id", "id"),
    )
    op.create_index("ix_node_file", "nodes", ["snapshot_id", "path", "start_line"], unique=False)
    op.create_index("ix_node_name", "nodes", ["snapshot_id", "name"], unique=False)
    op.create_index("ix_node_qualname", "nodes", ["snapshot_id", "qualname"], unique=False)
    op.create_table(
        "runs",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("conversation_id", sa.Text(), nullable=False),
        sa.Column("snapshot_id", sa.Text(), nullable=False),
        sa.Column("base_snapshot_id", sa.Text(), nullable=True),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column("effective_mode", sa.Text(), nullable=False),
        sa.Column("selected_node_id", sa.Text(), nullable=True),
        sa.Column("usage", sa.JSON(), nullable=False),
        sa.Column("versions", sa.JSON(), nullable=False),
        sa.Column("audit", sa.JSON(), nullable=False),
        sa.Column("answer", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["base_snapshot_id"], ["snapshots.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["id"], ["jobs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["snapshot_id"], ["snapshots.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_run_history", "runs", ["conversation_id", "created_at"], unique=False)
    op.create_index(op.f("ix_runs_base_snapshot_id"), "runs", ["base_snapshot_id"], unique=False)
    op.create_table(
        "test_runs",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("job_id", sa.Text(), nullable=False),
        sa.Column("snapshot_id", sa.Text(), nullable=False),
        sa.Column("profile_id", sa.Text(), nullable=False),
        sa.Column("revision", sa.Text(), nullable=False),
        sa.Column("report", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["snapshot_id"], ["snapshots.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("job_id"),
    )
    op.create_table(
        "changes",
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("run_id", "position"),
    )
    op.create_table(
        "chunks",
        sa.Column("node_id", sa.Text(), nullable=True),
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("header", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("token_count", sa.Integer(), nullable=False),
        sa.Column("input_hash", sa.String(length=64), nullable=False),
        sa.Column("lexical", sa.Text(), nullable=False),
        sa.Column("clipped", sa.Boolean(), nullable=False),
        sa.Column("snapshot_id", sa.Text(), nullable=False),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.CheckConstraint("start_line >= 1 AND end_line >= start_line"),
        sa.CheckConstraint("token_count BETWEEN 1 AND 800"),
        sa.ForeignKeyConstraint(
            ["snapshot_id", "node_id"],
            ["nodes.snapshot_id", "nodes.id"],
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.ForeignKeyConstraint(
            ["snapshot_id", "path"], ["files.snapshot_id", "files.path"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("snapshot_id", "id"),
    )
    op.create_index("ix_chunk_node", "chunks", ["snapshot_id", "node_id"], unique=False)
    op.create_index("ix_chunk_path", "chunks", ["snapshot_id", "path", "start_line"], unique=False)
    op.create_table(
        "claims",
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("run_id", "position"),
    )
    op.create_table(
        "edges",
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("target", sa.Text(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("method", sa.Text(), nullable=False),
        sa.Column("resolution", sa.Text(), nullable=False),
        sa.Column("expression", sa.Text(), nullable=False),
        sa.Column("guards", sa.JSON(), nullable=False),
        sa.Column("snapshot_id", sa.Text(), nullable=False),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.CheckConstraint("resolution IN ('resolved','candidate')"),
        sa.CheckConstraint("start_line >= 1 AND end_line >= start_line"),
        sa.ForeignKeyConstraint(
            ["snapshot_id", "path"], ["files.snapshot_id", "files.path"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["snapshot_id", "source"],
            ["nodes.snapshot_id", "nodes.id"],
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.ForeignKeyConstraint(
            ["snapshot_id", "target"],
            ["nodes.snapshot_id", "nodes.id"],
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.PrimaryKeyConstraint("snapshot_id", "id"),
    )
    op.create_index("ix_edge_in", "edges", ["snapshot_id", "target", "type"], unique=False)
    op.create_index("ix_edge_out", "edges", ["snapshot_id", "source", "type"], unique=False)
    op.create_table(
        "feedback",
        sa.Column("session_id", sa.String(length=64), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("rating", sa.Text(), nullable=False),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("evidence_id", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["session_id"], ["sessions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("session_id", "run_id"),
    )
    op.create_table(
        "run_snapshots",
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("snapshot_id", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["snapshot_id"], ["snapshots.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("run_id", "snapshot_id"),
    )
    op.create_table(
        "unresolved_refs",
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("expression", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("guards", sa.JSON(), nullable=False),
        sa.Column("snapshot_id", sa.Text(), nullable=False),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.CheckConstraint("start_line >= 1 AND end_line >= start_line"),
        sa.ForeignKeyConstraint(
            ["snapshot_id", "path"], ["files.snapshot_id", "files.path"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["snapshot_id", "source"],
            ["nodes.snapshot_id", "nodes.id"],
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.PrimaryKeyConstraint("snapshot_id", "id"),
    )
    op.create_index("ix_ref_out", "unresolved_refs", ["snapshot_id", "source"], unique=False)
    op.create_table(
        "embeddings",
        sa.Column("snapshot_id", sa.Text(), nullable=False),
        sa.Column("chunk_id", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("input_hash", sa.String(length=64), nullable=False),
        sa.Column("vector", Vector(1024).with_variant(sa.LargeBinary(), "sqlite"), nullable=False),
        sa.ForeignKeyConstraint(
            ["snapshot_id", "chunk_id"], ["chunks.snapshot_id", "chunks.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("snapshot_id", "chunk_id"),
    )
    op.create_index("ix_embedding_reuse", "embeddings", ["model", "input_hash"], unique=False)
    op.create_table(
        "evidence",
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("snapshot_id", sa.Text(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.CheckConstraint("start_line >= 1 AND end_line >= start_line"),
        sa.ForeignKeyConstraint(
            ["run_id", "snapshot_id"],
            ["run_snapshots.run_id", "run_snapshots.snapshot_id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["snapshot_id", "path"], ["files.snapshot_id", "files.path"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("run_id", "id"),
    )
    op.create_table(
        "claim_evidence",
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("evidence_id", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["run_id", "evidence_id"], ["evidence.run_id", "evidence.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["run_id", "position"], ["claims.run_id", "claims.position"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("run_id", "position", "evidence_id"),
    )


def downgrade() -> None:
    op.drop_table("claim_evidence")
    op.drop_table("evidence")
    op.drop_index("ix_embedding_reuse", table_name="embeddings")
    op.drop_table("embeddings")
    op.drop_index("ix_ref_out", table_name="unresolved_refs")
    op.drop_table("unresolved_refs")
    op.drop_table("run_snapshots")
    op.drop_table("feedback")
    op.drop_index("ix_edge_out", table_name="edges")
    op.drop_index("ix_edge_in", table_name="edges")
    op.drop_table("edges")
    op.drop_table("claims")
    op.drop_index("ix_chunk_path", table_name="chunks")
    op.drop_index("ix_chunk_node", table_name="chunks")
    op.drop_table("chunks")
    op.drop_table("changes")
    op.drop_table("test_runs")
    op.drop_index(op.f("ix_runs_base_snapshot_id"), table_name="runs")
    op.drop_index("ix_run_history", table_name="runs")
    op.drop_table("runs")
    op.drop_index("ix_node_qualname", table_name="nodes")
    op.drop_index("ix_node_name", table_name="nodes")
    op.drop_index("ix_node_file", table_name="nodes")
    op.drop_table("nodes")
    op.drop_table("events")
    op.drop_index(op.f("ix_snapshot_access_last_used_at"), table_name="snapshot_access")
    op.drop_table("snapshot_access")
    op.drop_index("ix_queue", table_name="jobs")
    op.drop_index(op.f("ix_jobs_waiting_for"), table_name="jobs")
    op.drop_index(op.f("ix_jobs_snapshot_id"), table_name="jobs")
    op.drop_index("ix_job_user", table_name="jobs")
    op.drop_table("jobs")
    op.drop_index(op.f("ix_files_digest"), table_name="files")
    op.drop_table("files")
    op.drop_index(op.f("ix_conversations_last_used_at"), table_name="conversations")
    op.drop_index("ix_conversation_owner", table_name="conversations")
    op.drop_table("conversations")
    op.drop_index(
        "uq_snapshot_active",
        table_name="snapshots",
        postgresql_where=sa.text("status IN ('building','ready','partial')"),
        sqlite_where=sa.text("status IN ('building','ready','partial')"),
    )
    op.drop_index(op.f("ix_snapshots_last_used_at"), table_name="snapshots")
    op.drop_table("snapshots")
    op.drop_table("idempotency")
    op.drop_table("spend")
    op.drop_index(op.f("ix_sessions_last_used_at"), table_name="sessions")
    op.drop_index(op.f("ix_sessions_expires_at"), table_name="sessions")
    op.drop_table("sessions")
    op.drop_index(op.f("ix_reservations_operation"), table_name="reservations")
    op.drop_table("reservations")
    op.drop_table("repositories")
    op.drop_table("rate_windows")
    op.drop_index("ix_observation_time", table_name="observations")
    op.drop_table("observations")
