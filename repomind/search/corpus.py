"""Immutable per-snapshot working set. Grants and guest data are never cached here."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict, defaultdict
from concurrent.futures import Future
from dataclasses import asdict, fields
from typing import Any

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import defer

from repomind.analysis.chunks import Fragment
from repomind.analysis.linker import Edge, Unknown
from repomind.analysis.parser import Symbol
from repomind.errors import bad_range, integrity_error, not_found
from repomind.ingest.paths import source_url
from repomind.search.encoders import Vector
from repomind.store.blobs import Storage, read_lines
from repomind.store.db import Database
from repomind.store.index import PUBLISHED
from repomind.store.schema import (
    Chunk,
    EdgeRow,
    Embedding,
    Node,
    Repository,
    Snapshot,
    SourceFile,
    Unresolved,
)

type Data = dict[str, Any]


def _copy[T](cls: type[T], row: Any) -> T:
    return cls(**{key.name: getattr(row, key.name) for key in fields(cls)})  # type: ignore[arg-type]


class Corpus:
    def __init__(self, db: Database, store: Storage, snapshot: Snapshot, repo: Repository):
        self.db = db
        self.store = store
        self.snapshot = snapshot
        self.repo = repo
        self.id = snapshot.id
        self.nodes: dict[str, Symbol] = {}
        self.by_name: dict[str, list[Symbol]] = defaultdict(list)
        self.by_path: dict[str, list[Symbol]] = defaultdict(list)
        self.outgoing: dict[str, list[Edge]] = defaultdict(list)
        self.incoming: dict[str, list[Edge]] = defaultdict(list)
        self.unknown: dict[str, list[Unknown]] = defaultdict(list)
        self.fragments: dict[str, Fragment] = {}
        self.node_chunks: dict[str, list[Fragment]] = defaultdict(list)
        self.file_chunks: dict[str, list[Fragment]] = defaultdict(list)
        self.vector_ids: list[str] = []
        self.matrix: Vector | None = None
        if not repo.accessible or snapshot.status not in PUBLISHED or snapshot.repo_id != repo.id:
            raise not_found()
        with db.transaction() as session:
            self.files = {
                file.path: file
                for file in session.scalars(
                    select(SourceFile)
                    .where(SourceFile.snapshot_id == self.id)
                    .options(defer(SourceFile.analysis))
                    .order_by(SourceFile.path)
                )
            }
            for node in session.scalars(
                select(Node)
                .where(Node.snapshot_id == self.id)
                .order_by(Node.path, Node.start_line, Node.id)
            ):
                symbol = _copy(Symbol, node)
                self.nodes[symbol.id] = symbol
                self.by_path[symbol.path].append(symbol)
                if symbol.kind != "file":
                    for name in {symbol.name, symbol.qualname}:
                        self.by_name[name].append(symbol)
            # Follow an explicitly resolved public import. Do not equate unrelated suffixes.
            for symbol in self.nodes.values():
                if symbol.kind != "module":
                    continue
                for alias in symbol.meta.get("imports", ()):
                    imported = self.nodes.get(alias.get("target", ""))
                    if imported:
                        key = f"{symbol.qualname}.{alias['name']}"
                        if imported not in self.by_name[key]:
                            self.by_name[key].append(imported)
            for record in session.scalars(
                select(EdgeRow)
                .where(EdgeRow.snapshot_id == self.id)
                .order_by(EdgeRow.start_line, EdgeRow.id)
            ):
                edge = _copy(Edge, record)
                if edge.source not in self.nodes or edge.target not in self.nodes:
                    raise integrity_error()
                self.outgoing[edge.source].append(edge)
                self.incoming[edge.target].append(edge)
            for ref in session.scalars(
                select(Unresolved)
                .where(Unresolved.snapshot_id == self.id)
                .order_by(Unresolved.start_line)
            ):
                self.unknown[ref.source].append(_copy(Unknown, ref))
            for chunk in session.scalars(
                select(Chunk)
                .where(Chunk.snapshot_id == self.id)
                .order_by(Chunk.path, Chunk.start_line)
            ):
                frag = _copy(Fragment, chunk)
                self.fragments[frag.id] = frag
                self.file_chunks[frag.path].append(frag)
                if frag.node_id:
                    self.node_chunks[frag.node_id].append(frag)
            if db.local and "vector" in snapshot.manifest["channels"]:
                vectors = []
                for cid, vector in session.execute(
                    select(Embedding.chunk_id, Embedding.vector).where(
                        Embedding.snapshot_id == self.id
                    )
                ):
                    self.vector_ids.append(cid)
                    vectors.append(vector)
                if vectors:
                    self.matrix = np.array(vectors, dtype=np.float32)
        if not self.files or len(self.fragments) != snapshot.manifest["chunks"]:
            raise integrity_error()

    def file(self, path: str) -> SourceFile:
        file = self.files.get(path)
        if not file:
            raise not_found()
        return file

    def node(self, key: str) -> Symbol:
        node = self.nodes.get(key)
        if not node:
            raise not_found()
        return node

    def location(self, path: str, start: int, end: int) -> Data:
        if start < 1 or end < start or end > self.file(path).line_count:
            raise bad_range()
        return {
            "snapshot_id": self.id,
            "sha": self.snapshot.sha,
            "path": path,
            "start_line": start,
            "end_line": end,
            "url": source_url(self.repo.name, self.snapshot.sha, path, start, end),
        }

    def read(self, path: str, start: int, end: int) -> Data:
        coords = self.location(path, start, end)
        if end - start >= 120:
            raise bad_range()
        file = self.file(path)
        rows = read_lines(self.store, file)
        return {
            **coords,
            "text": "\n".join(rows[start - 1 : end]),
            "line_count": len(rows),
            "language": file.language,
            "role": file.role,
        }

    def definition(self, node: Symbol) -> Data:
        header = node.meta.get("header_end", node.start_line)
        end = min(node.end_line, node.start_line + 119, max(header, node.start_line + 2))
        return {
            **self.location(node.path, node.start_line, end),
            "id": node.id,
            "label": node.qualname,
            "kind": node.kind,
            "role": self.file(node.path).role,
            "signature": node.signature,
            "symbol_end": node.end_line,
            "parent_id": node.parent_id,
        }

    def site(self, edge: Edge | Unknown) -> Data:
        start = edge.start_line
        for guard in edge.guards:
            if edge.end_line - guard["line"] < 24:
                start = min(start, guard["line"])
        return self.location(edge.path, start, min(start + 119, edge.end_line))

    def relation(self, edge: Edge) -> Data:
        return {**asdict(edge), "site": self.site(edge)}

    def unresolved(self, ref: Unknown) -> Data:
        return {**asdict(ref), "site": self.site(ref)}

    def definition_chunk(self, node: Symbol) -> Fragment | None:
        fragments = self.node_chunks.get(node.id, [])
        if fragments:
            return fragments[0]
        return next(
            (
                f
                for f in self.file_chunks.get(node.path, [])
                if f.start_line <= node.start_line <= f.end_line
            ),
            None,
        )

    def fragment_node(self, frag: Fragment) -> Symbol | None:
        return self.nodes.get(frag.node_id or "")

    def resolve(self, name: str) -> list[Symbol]:
        if not name:
            return []
        items = self.by_name.get(name)
        if not items and "." in name:
            items = [
                node
                for node in self.by_name.get(name.rsplit(".", 1)[-1], [])
                if node.qualname.endswith("." + name)
            ]
        return sorted(
            items or [],
            key=lambda node: (
                self.files[node.path].role != "implementation",
                node.path.endswith(".pyi"),
                bool(node.meta.get("overload")),
                node.kind == "variable",
                node.path,
                node.start_line,
            ),
        )


class CorpusCache:
    def __init__(self, db: Database, store: Storage, max_size: int = 4, ttl: int = 300):
        self.db = db
        self.store = store
        self.max_size = max_size
        self.ttl = ttl
        self.cache: OrderedDict[str, tuple[float, Corpus]] = OrderedDict()
        self.pending: dict[str, tuple[str, Future[Corpus]]] = {}
        self.lock = threading.Lock()

    def evict(self, snapshot_id: str | None = None) -> None:
        with self.lock:
            if snapshot_id:
                self.cache.pop(snapshot_id, None)
                self.pending.pop(snapshot_id, None)
            else:
                self.cache.clear()
                self.pending.clear()

    def load(self, snapshot: Snapshot, repo: Repository) -> Corpus:
        # The caller always passes a newly authorized pair, even on a hot hit.
        if not repo.accessible or snapshot.status not in PUBLISHED or repo.id != snapshot.repo_id:
            raise not_found()
        with self.lock:
            for key, (when, _) in list(self.cache.items()):
                if time.monotonic() - when > self.ttl:
                    self.cache.pop(key)
            cached = self.cache.get(snapshot.id)
            if cached and cached[1].repo.name == repo.name:
                self.cache.move_to_end(snapshot.id)
                return cached[1]
            pending = self.pending.get(snapshot.id)
            if pending is None or pending[0] != repo.name:
                pending = None
                entry = (repo.name, Future[Corpus]())
                self.pending[snapshot.id] = entry
        # A burst of readers shares one materialization. Other snapshots load independently.
        if pending is not None:
            return pending[1].result()
        loading = entry[1]
        try:
            loaded = Corpus(self.db, self.store, snapshot, repo)
        except BaseException as exc:
            with self.lock:
                if self.pending.get(snapshot.id) is entry:
                    del self.pending[snapshot.id]
            loading.set_exception(exc)
            raise
        with self.lock:
            # Eviction or rename during a slow load must not restore stale cache entries.
            if self.pending.get(snapshot.id) is entry:
                del self.pending[snapshot.id]
                self.cache[snapshot.id] = (time.monotonic(), loaded)
                while len(self.cache) > self.max_size:
                    self.cache.popitem(last=False)
        loading.set_result(loaded)
        return loaded
