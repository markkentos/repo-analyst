from alembic import context
from pgvector.sqlalchemy import Vector
from sqlalchemy import engine_from_config, pool

from repomind.config import Settings
from repomind.store.schema import Base, UTCDate

config = context.config
metadata = Base.metadata


def render(kind, obj, autogen_context):
    if kind == "type":
        if isinstance(obj, UTCDate):
            return "sa.DateTime(timezone=True)"
        if isinstance(obj, Vector):
            autogen_context.imports.add("from pgvector.sqlalchemy import Vector")
            return "Vector(1024).with_variant(sa.LargeBinary(), 'sqlite')"
    return False


def include_object(obj, name, kind, reflected, compare_to):
    return not (kind == "index" and name == "ix_chunk_lexical_gin")


def migrate(connection=None):
    if connection is None:
        context.configure(
            url=Settings().database_url,
            target_metadata=metadata,
            literal_binds=True,
            dialect_opts={"paramstyle": "named"},
        )
    else:
        context.configure(
            connection=connection,
            version_table_schema=(
                connection.dialect.default_schema_name
                if connection.dialect.name == "postgresql"
                else None
            ),
            target_metadata=metadata,
            render_item=render,
            include_object=include_object,
        )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    migrate()
elif "connection" in config.attributes:
    migrate(config.attributes["connection"])
else:
    settings = Settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    engine = engine_from_config(
        {"sqlalchemy.url": settings.database_url}, prefix="sqlalchemy.", poolclass=pool.NullPool
    )
    with engine.connect() as conn:
        migrate(conn)
