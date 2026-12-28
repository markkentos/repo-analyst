from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from threading import RLock
from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from repomind.config import Settings

ROOT = Path(__file__).resolve().parents[2]


def _sqlite_config(dbapi_connection: Any, _: Any) -> None:
    dbapi_connection.execute("PRAGMA foreign_keys=ON")
    dbapi_connection.execute("PRAGMA busy_timeout=15000")
    dbapi_connection.execute("PRAGMA journal_mode=WAL")


class Database:
    def __init__(self, settings: Settings):
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings = settings
        self.local = settings.database_url.startswith("sqlite")
        self.memory = self.local and settings.database_url.endswith((":memory:", "://"))
        options: dict[str, Any] = {"pool_pre_ping": True, "hide_parameters": True}
        if self.local:
            options["connect_args"] = {"check_same_thread": False}
        if self.memory:
            options["poolclass"] = StaticPool
        self.engine = create_engine(settings.database_url, **options)
        self.lock = RLock()
        if self.local:
            event.listen(self.engine, "connect", _sqlite_config)
        self.session = sessionmaker(self.engine, expire_on_commit=False)

    def migrate(self, revision: str = "head") -> None:
        config = Config(str(ROOT / "alembic.ini"))
        with self.engine.begin() as conn:
            config.attributes["connection"] = conn
            command.upgrade(config, revision)

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[Session]:
        with self.lock if self.memory else nullcontext(), self.session.begin() as session:
            if self.local and write:
                # A deferred SQLite read followed by a write can fail immediately on contention.
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            yield session

    def close(self) -> None:
        self.engine.dispose()
