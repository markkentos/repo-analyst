from __future__ import annotations

import numpy as np
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from repomind.errors import Problem
from repomind.ingest.build import Builder
from repomind.ingest.content import Entry
from repomind.ingest.github import Project, Revision
from repomind.store.blobs import LocalStore, object_key, read_lines, storage
from repomind.store.db import Database
from repomind.store.index import Reuse, begin_snapshot, publish
from repomind.store.schema import EdgeRow, Embedding, Node, Snapshot, SourceFile
from tests.conftest import seed
from tests.fakes import SHA


def test_storage_and_snapshot_reuse(db: Database):
    source = "def hello():\r\n    return 'Привет'\r\n"
    entry = Entry("app.py", "file", len(source.encode()), source.encode)
    snap = seed(db, {"app.py": source})
    store = storage(db.settings)
    with db.transaction(write=True) as session:
        prev, created = begin_snapshot(
            session, Revision(Project(123, "acme/demo", "main"), SHA), "", db.settings
        )
        assert not created and prev.id == snap.id
        assert prev.last_used_at.tzinfo
        file = session.get(SourceFile, (snap.id, "app.py"))
        assert file and file.status == "parsed" and file.reason is None
        assert read_lines(store, file) == ["def hello():", "    return 'Привет'"]
        emb = session.scalar(select(Embedding))
        assert emb and np.isclose(np.linalg.norm(emb.vector), 1.0)
    fresh = Reuse(db, snap.repo_id).builder().build([entry], "")
    assert fresh.manifest["stages"]["embed"]["reused"] == 1
    assert len(fresh.parsed) == 1
    with pytest.raises(Problem, match="SNAPSHOT_IMMUTABLE"), db.transaction(write=True) as session:
        publish(session, snap.id, fresh, db.settings, store)
    assert isinstance(store, LocalStore)
    (store.root / object_key(file.digest)).write_bytes(b"corrupt")
    with pytest.raises(Problem, match="INDEX_INTEGRITY_ERROR"):
        read_lines(store, file)
    with pytest.raises(Problem, match="INDEX_INTEGRITY_ERROR"):
        store.get("../secret")


def test_fk_blocks_cross_version_edges(db: Database):
    a = seed(db, {"test.py": "def one(): pass"})
    b = seed(db, {"file.py": "def two(): pass"}, sha="b" * 40)
    with pytest.raises(IntegrityError), db.transaction(write=True) as session:
        foreign = session.scalar(select(Node.id).where(Node.snapshot_id == b.id))
        session.add(
            EdgeRow(
                snapshot_id=a.id,
                id="bad",
                source=foreign,
                target=foreign,
                path="test.py",
                start_line=1,
                end_line=1,
                type="calls",
                method="wrong",
                resolution="resolved",
                expression="bad",
                guards=[],
            )
        )


def test_rollback_does_not_publish(db: Database):
    entries = [Entry("a.py", "file", 4, lambda: b"pass")]
    build = Builder(db.settings).build(entries, "")
    with db.transaction(write=True) as session:
        snap, _ = begin_snapshot(
            session, Revision(Project(123, "acme/demo", "main"), SHA), "", db.settings
        )
    with pytest.raises(RuntimeError), db.transaction(write=True) as session:
        publish(session, snap.id, build, db.settings, storage(db.settings))
        raise RuntimeError("lost lease")
    with db.transaction(write=True) as session:
        assert session.get(Snapshot, snap.id).status == "building"
        assert not session.scalar(select(func.count()).select_from(SourceFile))
        snap = publish(session, snap.id, build, db.settings, storage(db.settings))
        assert snap.status == "ready"
