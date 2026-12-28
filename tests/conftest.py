from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from repomind.config import Settings
from repomind.ingest.build import Builder
from repomind.ingest.content import Entry
from repomind.ingest.github import Project, Revision
from repomind.store.blobs import storage
from repomind.store.db import Database
from repomind.store.index import begin_snapshot, publish
from repomind.store.schema import Snapshot, uid
from tests.fakes import SHA

POSTGRES = os.getenv("REPOMIND_TEST_DATABASE")
pytest_plugins = ["tests.http"]


@pytest.fixture(params=["sqlite"] + (["postgres"] if POSTGRES else []))
def db(tmp_path: Path, request) -> Iterator[Database]:
    url = f"sqlite:///{(tmp_path / 'repomind.sqlite').as_posix()}"
    engine = None
    name = "test_" + uid().replace("-", "_").lower()
    if request.param == "postgres":
        assert POSTGRES and (make_url(POSTGRES).database or "").endswith("_test")
        engine = create_engine(POSTGRES)
        with engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            conn.execute(text(f'CREATE SCHEMA "{name}"'))
        url = (
            make_url(POSTGRES)
            .update_query_dict({"options": f"-csearch_path={name},public"})
            .render_as_string(hide_password=False)
        )
    instance = Database(Settings(_env_file=None, database_url=url, data_dir=tmp_path))
    try:
        instance.migrate()
        if request.param == "postgres":
            with instance.transaction() as session:
                assert session.scalar(text("select current_schema()")) == name
                assert session.scalar(
                    text("select to_regclass(:table)"), {"table": name + ".snapshots"}
                )
        yield instance
    finally:
        instance.close()
        if engine:
            with engine.begin() as conn:
                conn.execute(text(f'DROP SCHEMA "{name}" CASCADE'))
            engine.dispose()


def seed(
    db: Database,
    files: dict[str, str],
    sha: str = SHA,
    scope: str = "",
    pinned: bool = True,
    project: Project = Project(123, "acme/demo", "main"),
    tag: str | None = None,
) -> Snapshot:
    data = [Entry(p, "file", len(t.encode()), t.encode) for p, t in files.items()]
    build = Builder(db.settings).build(data, scope)
    with db.transaction(write=True) as session:
        snap, created = begin_snapshot(session, Revision(project, sha), scope, db.settings)
        assert created
        snap = publish(session, snap.id, build, db.settings, storage(db.settings))
        snap.pinned = pinned
        snap.tag = tag
    return snap
