"""Use the simple dictionary for identifiers in the code index."""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            "CREATE INDEX ix_chunk_lexical_gin ON chunks "
            "USING gin (to_tsvector('simple'::regconfig, lexical))"
        )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.drop_index("ix_chunk_lexical_gin", table_name="chunks")
