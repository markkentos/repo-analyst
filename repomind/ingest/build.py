"""Pure build stages. Publication and access grants are handled in a separate transaction."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from repomind.analysis.chunks import Fragment, chunk
from repomind.analysis.isolation import isolated_parse
from repomind.analysis.linker import Graph, Resolver
from repomind.analysis.parser import Parsed, Symbol, stable_id
from repomind.config import EMBED_DIM, Settings
from repomind.errors import Problem, import_limit, integrity_error
from repomind.ingest.content import Coverage, Document, Entry, Skip, filter_entries, lines
from repomind.search.encoders import Encoder, Vector, make_encoder
from repomind.search.lexicon import tokens
from repomind.telemetry import observe

log = logging.getLogger(__name__)
type Progress = Callable[[str, dict[str, Any]], None]
type ParseReuse = Callable[[list[Document]], dict[str, Parsed]]
type EmbeddingReuse = Callable[[list[str]], dict[str, Vector]]


@dataclass(slots=True)
class Build:
    docs: list[Document]
    coverage: Coverage
    parsed: dict[str, Parsed]
    graph: Graph
    fragments: list[Fragment]
    vectors: dict[str, Vector]
    manifest: dict[str, Any]

    @property
    def status(self) -> str:
        return "partial" if self.manifest["warnings"] else "ready"


@dataclass(slots=True)
class Builder:
    settings: Settings
    progress: Progress | None = None
    encoder: Encoder | None = None
    reuse_parsed: ParseReuse | None = None
    reuse_embeddings: EmbeddingReuse | None = None
    stages: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def report(self, name: str, **counters: Any) -> None:
        if self.progress:
            self.progress(name, counters)

    @contextmanager
    def stage(self, name: str):
        self.report(name)
        start = time.monotonic()
        before = len(self.warnings)
        counters: dict[str, Any] = {}
        with observe("index", name) as sample:
            yield counters
            sample.counts.update(counters)
        self.stages[name] = {
            "duration_ms": round((time.monotonic() - start) * 1000),
            "warnings": len(self.warnings) - before,
            **counters,
        }
        self.report(name, **self.stages[name], complete=True)

    def _parse(self, docs: list[Document], coverage: Coverage) -> dict[str, Parsed]:
        cached = self.reuse_parsed(docs) if self.reuse_parsed else {}
        # Reuse must not let SQL row order or cache hits change the graph traversal order.
        parsed: dict[str, Parsed] = {}
        for index, doc in enumerate(docs, 1):
            if doc.language == "python":
                result = cached.get(doc.path) or isolated_parse(doc, self.settings.limits)
                if isinstance(result, Parsed):
                    parsed[doc.path] = result
                    coverage.parsed += 1
                else:
                    coverage.skips.append(Skip(doc.path, result, "parse"))
                    coverage.text_only += 1
            else:
                coverage.text_only += 1
            if index % 10 == 0 or index == len(docs):
                self.report(
                    "parse",
                    done=index,
                    total=len(docs),
                    parsed=coverage.parsed,
                    skipped=len(coverage.skips),
                )
        return parsed

    def _encode(self, fragments: list[Fragment], counters: dict[str, Any]) -> dict[str, Vector]:
        if not self.encoder:
            return {}
        unique = {frag.input_hash: frag for frag in fragments}
        vectors = self.reuse_embeddings(list(unique)) if self.reuse_embeddings else {}
        counters["reused"] = len(vectors)
        todo = sorted(
            (f for h, f in unique.items() if h not in vectors), key=lambda f: f.token_count
        )
        size = 4 if self.settings.encoder == "qwen" else 128
        for offset in range(0, len(todo), size):
            batch = todo[offset : offset + size]
            try:
                encoded = self.encoder.encode([frag.model_input for frag in batch])
            except Problem:
                raise
            except Exception:
                # Publishing a mixture of models, dimensions or incomplete vectors would
                # silently skew ranking. Disable the channel for the entire snapshot.
                self.warnings.append("ENCODER_UNAVAILABLE")
                return {}
            if len(encoded) != len(batch):
                raise integrity_error()
            for item, vector in zip(batch, encoded, strict=True):
                vectors[item.input_hash] = vector
            self.report("embed", done=len(vectors), total=len(unique), reused=counters["reused"])
        return vectors

    def build(
        self,
        entries: Iterable[Entry],
        scope: str,
        tree_complete: bool = True,
        *,
        lazy_reads: Callable[[], dict[str, int]] | None = None,
    ) -> Build:
        with self.stage("filter") as counters:
            docs, cov = filter_entries(
                entries,
                scope,
                self.settings.limits,
                tree_complete=tree_complete,
                progress=lambda c: self.report(
                    "filter", done=c.entries, admitted=c.admitted, skipped=len(c.skips)
                ),
            )
            if lazy_reads:
                counters.update(lazy_reads())
            counters.update(
                entries=cov.entries,
                admitted=len(docs),
                skipped=len(cov.skips),
                bytes=sum(len(d.raw) for d in docs),
            )
            if not tree_complete:
                self.warnings.append("TREE_INCOMPLETE")
            if cov.report()["errors"]:
                self.warnings.append("FILES_SKIPPED")
        with self.stage("parse") as counters:
            parsed = self._parse(docs, cov)
            if any(skip.stage == "parse" for skip in cov.skips):
                self.warnings.append("TEXT_FALLBACK")
            counters.update(parsed=cov.parsed, text_only=cov.text_only, skipped=len(cov.skips))
        with self.stage("link") as counters:
            graph = Resolver(
                parsed.values(), {doc.path for doc in docs if doc.role == "test"}
            ).link()
            for doc in docs:
                if doc.path not in parsed:
                    key = stable_id(doc.path, doc.path, "file", 1, 0)
                    graph.nodes[key] = Symbol(
                        key, doc.path, doc.path, doc.path, "file", None, 1, doc.line_count
                    )
            counters.update(
                nodes=len(graph.nodes), edges=len(graph.edges), unresolved=len(graph.unresolved)
            )
        with self.stage("chunk") as counters:
            if self.encoder is None:
                try:
                    self.encoder = make_encoder(self.settings)
                except (ImportError, ValueError, OSError, RuntimeError):
                    self.warnings.append("ENCODER_UNAVAILABLE")
            count = self.encoder.count if self.encoder else tokens
            fragments = []
            total = 0
            for doc in docs:
                parts = chunk(doc, parsed.get(doc.path), count)
                total += sum(part.token_count for part in parts)
                if total > self.settings.limits.corpus_tokens:
                    raise import_limit("corpus_tokens")
                fragments.extend(parts)
            if any(part.clipped for part in fragments):
                self.warnings.append("LONG_LINES_CLIPPED")
            counters.update(tokens=total, chunks=len(fragments))
        with self.stage("embed") as counters:
            vectors = self._encode(fragments, counters)
            counters.update(vectors=len(vectors))
        with self.stage("validate") as counters:
            validate(docs, graph, fragments, vectors)
            counters.update(files=len(docs))
        manifest = {
            "versions": self.settings.versions,
            "stages": self.stages,
            "channels": ["exact", "lexical", "graph"] + (["vector"] if vectors else []),
            "warnings": self.warnings,
            "coverage": cov.report(),
            "tokens": total,
            "chunks": len(fragments),
            "nodes": len(graph.nodes),
            "edges": len(graph.edges),
            "unresolved": len(graph.unresolved),
        }
        return Build(docs, cov, parsed, graph, fragments, vectors, manifest)


def validate(
    docs: Sequence[Document], graph: Graph, fragments: list[Fragment], vectors: dict[str, Vector]
) -> None:
    if not fragments:
        raise Problem("NO_INDEXABLE_FILES", "Нет непустых фрагментов для поиска.")
    rows = {doc.path: lines(doc.text) for doc in docs}

    def check_range(path: str, start: int, end: int) -> None:
        if not (1 <= start <= end <= len(rows.get(path, []))):
            raise integrity_error()

    for symbol in graph.nodes.values():
        check_range(symbol.path, symbol.start_line, symbol.end_line)
        if symbol.parent_id and symbol.parent_id not in graph.nodes:
            raise integrity_error()
    for edge in graph.edges:
        check_range(edge.path, edge.start_line, edge.end_line)
        if (
            edge.source not in graph.nodes
            or edge.target not in graph.nodes
            or graph.nodes[edge.source].path != edge.path
        ):
            raise integrity_error()
    for ref in graph.unresolved:
        check_range(ref.path, ref.start_line, ref.end_line)
        if ref.source not in graph.nodes:
            raise integrity_error()
    for frag in fragments:
        check_range(frag.path, frag.start_line, frag.end_line)
        if frag.node_id and frag.node_id not in graph.nodes:
            raise integrity_error()
        source = "\n".join(rows[frag.path][frag.start_line - 1 : frag.end_line])
        if (not frag.clipped and source != frag.body) or not source.startswith(frag.body):
            raise integrity_error()
        if vectors and frag.input_hash not in vectors:
            raise integrity_error()
    for vector in vectors.values():
        if (
            vector.shape != (EMBED_DIM,)
            or not np.isfinite(vector).all()
            or abs(float(np.linalg.norm(vector)) - 1) > 1e-3
        ):
            raise integrity_error()
