"""Atomic snapshot publication. Reuse applies to content, never to session access."""

from __future__ import annotations

import time
from collections.abc import Iterable
from dataclasses import asdict
from itertools import batched
from typing import Any

import numpy as np
from sqlalchemy import insert, select, text, tuple_
from sqlalchemy.orm import Session

from repomind.analysis.parser import Parsed, stable_id
from repomind.config import Settings
from repomind.errors import Problem, integrity_error
from repomind.ingest.build import Build, Builder
from repomind.ingest.content import Document
from repomind.ingest.github import Project, Revision
from repomind.search.encoders import Encoder, Vector
from repomind.store.blobs import Storage
from repomind.store.db import Database
from repomind.store.schema import (
    Base,
    Chunk,
    EdgeRow,
    Embedding,
    Node,
    Repository,
    Snapshot,
    SourceFile,
    Unresolved,
    now,
)

PUBLISHED = ("ready", "partial")


def storage_lock(session: Session) -> None:
    if session.get_bind().dialect.name == "postgresql":
        session.execute(text("SELECT pg_advisory_xact_lock(82734123)"))


def register_repository(session: Session, project: Project) -> Repository:
    # Serialize even the first insertion for a GitHub id. SQLite uses BEGIN IMMEDIATE.
    if session.get_bind().dialect.name == "postgresql":
        session.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": -project.id})
    row = session.scalar(
        select(Repository)
        .where(Repository.provider == "github", Repository.external_id == project.id)
        .with_for_update()
    )
    if not row:
        row = Repository(external_id=project.id, name=project.name)
        session.add(row)
        session.flush()
    else:
        row.checked_at = now()
        row.name = project.name
        row.accessible = True
    return row


def begin_snapshot(
    session: Session, revision: Revision, scope: str, settings: Settings
) -> tuple[Snapshot, bool]:
    repo = register_repository(session, revision.project)
    snap = session.scalar(
        select(Snapshot)
        .where(
            Snapshot.repo_id == repo.id,
            Snapshot.sha == revision.sha,
            Snapshot.scope == scope,
            Snapshot.index_version == settings.index_version,
            Snapshot.status.in_(("building", *PUBLISHED)),
        )
        .with_for_update()
    )
    if snap:
        return snap, False
    snap = Snapshot(
        repo_id=repo.id, sha=revision.sha, scope=scope, index_version=settings.index_version
    )
    session.add(snap)
    session.flush()
    return snap, True


def embedding_key(settings: Settings) -> str:
    return "/".join(settings.versions[key] for key in ("encoder", "preprocess"))


class Reuse:
    def __init__(self, db: Database, repo_id: str):
        self.db = db
        self.repo_id = repo_id

    def parsed(self, docs: list[Document]) -> dict[str, Parsed]:
        parsed: dict[str, Parsed] = {}
        pairs = [(doc.path, doc.digest) for doc in docs if doc.language == "python"]
        with self.db.transaction() as session:
            for group in batched(pairs, 200):
                records = session.execute(
                    select(SourceFile.path, SourceFile.analysis)
                    .join(Snapshot)
                    .where(
                        Snapshot.status.in_(PUBLISHED),
                        Snapshot.repo_id == self.repo_id,
                        Snapshot.index_version == self.db.settings.index_version,
                        tuple_(SourceFile.path, SourceFile.digest).in_(group),
                        SourceFile.status == "parsed",
                    )
                )
                for path, analysis in records:
                    if path not in parsed and analysis:
                        parsed[path] = Parsed.load(analysis)
        return parsed

    def vectors(self, hashes: list[str]) -> dict[str, Vector]:
        cached: dict[str, Vector] = {}
        with self.db.transaction() as session:
            for group in batched(hashes, 500):
                records = session.execute(
                    select(Embedding.input_hash, Embedding.vector)
                    .join(Snapshot, Snapshot.id == Embedding.snapshot_id)
                    .where(
                        Snapshot.repo_id == self.repo_id,
                        Snapshot.status.in_(PUBLISHED),
                        Embedding.model == embedding_key(self.db.settings),
                        Embedding.input_hash.in_(group),
                    )
                )
                for key, vector in records:
                    cached[key] = np.asarray(vector, dtype=np.float32)
        return cached

    def builder(self, encoder: Encoder | None = None) -> Builder:
        return Builder(
            self.db.settings,
            encoder=encoder,
            reuse_parsed=self.parsed,
            reuse_embeddings=self.vectors,
        )


def _bulk(session: Session, model: type[Base], rows: Iterable[dict[str, Any]]) -> None:
    for batch in batched(rows, 300):
        session.execute(insert(model).execution_options(render_nulls=True), list(batch))


def publish(
    session: Session, snapshot_id: str, build: Build, settings: Settings, store: Storage
) -> Snapshot:
    start = time.monotonic()
    storage_lock(session)
    snapshot = session.get(Snapshot, snapshot_id, with_for_update=True, populate_existing=True)
    if not snapshot or snapshot.status != "building":
        raise Problem("SNAPSHOT_IMMUTABLE", "Нельзя изменить опубликованный снимок.", 409)
    if (
        snapshot.index_version != settings.index_version
        or build.manifest["versions"] != settings.versions
    ):
        raise integrity_error()
    errors = {s.path: s.code for s in build.coverage.skips if s.stage == "parse"}
    for doc in build.docs:
        store.put(doc.digest, doc.raw)
    _bulk(
        session,
        SourceFile,
        (
            {
                "snapshot_id": snapshot.id,
                "id": stable_id(doc.path, doc.path, "file", 1, 0),
                "path": doc.path,
                "language": doc.language,
                "role": doc.role,
                "encoding": doc.encoding,
                "line_count": doc.line_count,
                "digest": doc.digest,
                "status": "parsed" if doc.path in build.parsed else "text_only",
                "reason": errors.get(doc.path),
                "analysis": asdict(build.parsed[doc.path]) if doc.path in build.parsed else None,
            }
            for doc in build.docs
        ),
    )
    _bulk(
        session,
        Node,
        ({"snapshot_id": snapshot.id, **asdict(n)} for n in build.graph.nodes.values()),
    )
    _bulk(session, EdgeRow, ({"snapshot_id": snapshot.id, **asdict(e)} for e in build.graph.edges))
    _bulk(
        session,
        Unresolved,
        (
            {
                "snapshot_id": snapshot.id,
                "id": stable_id(i, r.source, r.start_line, r.expression),
                **asdict(r),
            }
            for i, r in enumerate(build.graph.unresolved)
        ),
    )
    _bulk(
        session, Chunk, ({"snapshot_id": snapshot.id, **asdict(frag)} for frag in build.fragments)
    )
    if build.vectors:
        model = embedding_key(settings)
        _bulk(
            session,
            Embedding,
            (
                {
                    "snapshot_id": snapshot.id,
                    "chunk_id": f.id,
                    "model": model,
                    "input_hash": f.input_hash,
                    "vector": build.vectors[f.input_hash],
                }
                for f in build.fragments
            ),
        )
    snapshot.status = build.status
    snapshot.last_used_at = now()
    snapshot.manifest = {
        **build.manifest,
        "stages": {
            **build.manifest["stages"],
            "publish": {
                "duration_ms": round((time.monotonic() - start) * 1000),
                "files": len(build.docs),
                "warnings": 0,
            },
        },
    }
    session.flush()
    return snapshot
