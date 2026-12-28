from __future__ import annotations

import math
import re
import time
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import numpy as np
from sqlalchemy import func, literal_column, select

from repomind.analysis.chunks import Fragment
from repomind.analysis.parser import Symbol
from repomind.search.corpus import Corpus, Data
from repomind.search.encoders import Encoder, Reranker
from repomind.search.graph import IMPACT, walk
from repomind.search.lexicon import lexemes, query_terms, russian
from repomind.store.index import embedding_key
from repomind.store.schema import Chunk, Embedding
from repomind.telemetry import count, measured

IDENTIFIER = re.compile(r"(?<!\w)[^\W\d]\w*(?:\.[^\W\d]\w*)*", re.UNICODE)
PATH = re.compile(r"[\w./-]+\.(?:pyi?|md|rst|txt|js|ts|go|toml|cfg|ya?ml|json)\b")
VARIANTS = ("B0", "B1", "B2", "B3", "B4")
RANKING_VERSION = "rrf-focus-3"


def name_weight(question: str, name: str) -> int:
    """Distinguish a code reference from an ordinary word such as 'session'."""
    if name == question.strip().strip(" ?!."):
        return 5
    boundary = re.escape(name)
    if re.search(rf"[\x60'\"]{boundary}[\x60'\"]|(?<!\w){boundary}\s*\(", question):
        return 5
    if "." in name:
        return 4
    if "_" in name or re.search(r"[a-z][A-Z]", name):
        return 3
    if re.search(
        rf"(?i)(?:\b(?:function|method|class|of|for|in|to|does|from|via|about|"
        rf"класс\w*|функци\w*|метод\w*|для|в|у|через|из)\s+{boundary}\b|"
        rf"\b{boundary}\s+(?:decorator|method|function|class|parameter|defin\w*)\b|"
        rf"\b{boundary}['’]s\b)",
        question,
    ):
        return 2
    if name[:1].isupper() or len(question.split()) <= 3:
        return 2
    return 1


def exact_symbols(corpus: Corpus, question: str) -> list[Symbol]:
    names = list(dict.fromkeys(IDENTIFIER.findall(question)))
    scores: dict[str, tuple[int, int]] = {}
    symbols: dict[str, Symbol] = {}
    for name in names:
        if len(name) <= 1 and question.strip() != name:
            continue
        if name != question.strip() and not query_terms(name, expand=False) and name.islower():
            continue
        found = corpus.resolve(name)
        if not found:
            continue
        weight = name_weight(question, name)
        for symbol in found[:50]:
            if symbol.meta.get("overload") and any(
                s.qualname == symbol.qualname
                and s.path == symbol.path
                and not s.meta.get("overload")
                for s in found
            ):
                continue
            score = (-weight, names.index(name))
            if symbol.id in scores and scores[symbol.id] <= score:
                continue
            symbols[symbol.id] = symbol
            scores[symbol.id] = score
    paths = set(PATH.findall(question))
    return sorted(
        symbols.values(),
        key=lambda node: (
            bool(paths) and node.path not in paths,
            scores[node.id][0],
            corpus.file(node.path).role != "implementation",
            node.kind == "variable",
            scores[node.id][1],
            node.qualname not in names,
            -sum(part in names for part in node.qualname.split(".")[:-1]),
            node.qualname.count("."),
            node.path,
            node.start_line,
        ),
    )[:10]


def explicit_names(c: Corpus, question: str) -> dict[str, int]:
    result: dict[str, int] = {}
    for name in dict.fromkeys(IDENTIFIER.findall(question)):
        if not (nodes := c.resolve(name)):
            continue
        strength = name_weight(question, name)
        for node in nodes[:50]:
            result[node.id] = max(strength, result.get(node.id, 0))
    return result


def rrf(
    channels: dict[str, list[str]], fragments: dict[str, Fragment], k: int = 60
) -> list[tuple[str, float]]:
    totals: dict[str, float] = defaultdict(float)
    exact = set(channels.get("exact", []))
    for ids in channels.values():
        for position, candidate in enumerate(dict.fromkeys(ids), 1):
            totals[candidate] += 1 / (k + position)
    return sorted(
        totals.items(),
        key=lambda pair: (
            -pair[1],
            pair[0] not in exact,
            fragments[pair[0]].path,
            fragments[pair[0]].start_line,
            pair[0],
        ),
    )


@dataclass(slots=True)
class Search:
    fragments: list[Fragment]
    audit: Data
    warnings: list[str]

    def rows(self, corpus: Corpus) -> list[Data]:
        result = []
        for i, frag in enumerate(self.fragments, 1):
            channels = {
                name: items.index(frag.id) + 1
                for name, items in self.audit["channels"].items()
                if frag.id in items
            }
            result.append(
                {
                    **corpus.location(frag.path, frag.start_line, frag.end_line),
                    "id": frag.id,
                    "node_id": frag.node_id,
                    "position": i,
                    "symbol": frag.symbol,
                    "kind": frag.kind,
                    "role": frag.role,
                    "matches": channels,
                    "preview": frag.body[:420],
                    "clipped": frag.clipped,
                }
            )
        return result


class Retriever:
    def __init__(self, corpus: Corpus, encoder: Encoder | None, reranker: Reranker | None = None):
        self.corpus = corpus
        self.encoder = encoder
        self.reranker = reranker

    def _lexical_pg(self, terms: list[str], prefix: str, kind: str | None) -> list[str]:
        if not terms:
            return []
        simple = literal_column("'simple'::regconfig", type_=None)  # type: ignore[var-annotated]
        fts = func.to_tsvector(simple, Chunk.lexical)
        query = func.to_tsquery(simple, " | ".join(f"'{term}'" for term in terms))
        statement = select(Chunk.id).where(Chunk.snapshot_id == self.corpus.id, fts.op("@@")(query))
        if prefix:
            statement = statement.where(Chunk.path.startswith(prefix, autoescape=True))
        if kind:
            statement = statement.where(Chunk.kind == kind)
        with self.corpus.db.transaction() as session:
            return list(
                session.scalars(
                    statement.order_by(
                        func.ts_rank_cd(fts, query, 32).desc(), Chunk.path, Chunk.start_line
                    ).limit(30)
                )
            )

    def _lexical(
        self,
        allowed: dict[str, Fragment],
        question: str,
        terms: list[str],
        prefix: str,
        kind: str | None,
    ) -> list[str]:
        if not terms:
            return []
        if not self.corpus.db.local:
            return self._lexical_pg(terms, prefix, kind)
        # Portable fallback for development. PostgreSQL uses ts_rank_cd above.
        words = set(terms)
        scores = []
        for item in allowed.values():
            values = item.lexical.split()
            seen = words.intersection(values)
            if not seen:
                continue
            counts = Counter(values)
            names = set(lexemes(item.symbol))
            score = sum(
                1 + min(2, math.log1p(counts[term])) + (4 if term in names else 0) for term in seen
            )
            score *= 1 + len(seen) / (len(words) + 1)
            score /= 1 + 0.001 * len(values)
            if item.role == "implementation":
                score *= 1.24
            if question.lower() in item.body.lower():
                score += 3
            scores.append((-score, item.path, item.start_line, item.id))
        return [s[-1] for s in sorted(scores)[:30]]

    def _vector(
        self, question: str, allowed: dict[str, Fragment], prefix: str, kind: str | None
    ) -> list[str]:
        c = self.corpus
        assert self.encoder
        q = self.encoder.encode([question], query=True)[0]
        if not c.db.local:
            dist = Embedding.vector.cosine_distance(q)
            statement = select(Embedding.chunk_id).where(
                Embedding.snapshot_id == c.id, Embedding.model == embedding_key(c.db.settings)
            )
            if prefix or kind:
                statement = statement.join(Chunk)
                if prefix:
                    statement = statement.where(Chunk.path.startswith(prefix, autoescape=True))
                if kind:
                    statement = statement.where(Chunk.kind == kind)
            with c.db.transaction() as session:
                return list(session.scalars(statement.order_by(dist, Embedding.chunk_id).limit(30)))
        if c.matrix is None:
            return []
        similarities = c.matrix @ q
        order = np.argsort(-similarities, kind="stable")
        return [c.vector_ids[i] for i in order if c.vector_ids[i] in allowed][:30]

    def _graph(
        self, seeds: list[str], mode: str, allowed: dict[str, Fragment]
    ) -> tuple[list[str], Data]:
        c = self.corpus
        types = ("calls",) if mode == "trace" else IMPACT
        direction = {"trace": "out", "impact": "in"}.get(mode, "both")
        walked = walk(c, seeds, direction, 2, types, 25, 40)
        candidates: dict[str, None] = {}
        for node in walked.nodes:
            if node in seeds:
                continue
            item = c.definition_chunk(c.node(node))
            if item and item.id in allowed:
                candidates[item.id] = None
        return list(candidates)[:20], {
            "seeds": seeds,
            "direction": direction,
            "edges": [edge.id for edge in walked.edges],
            "truncated": walked.truncated or len(candidates) > 20,
            "reason": walked.reason or ("candidates" if len(candidates) > 20 else None),
        }

    @measured("retrieval", "search")
    def run(
        self,
        question: str,
        mode: str = "ask",
        *,
        selected: str | None = None,
        variant: str = "B4",
        prefix: str = "",
        kind: str | None = None,
        expand: bool | None = None,
    ) -> Search:
        t0 = time.monotonic()
        if variant not in VARIANTS:
            raise ValueError("Invalid retrieval variant")
        c = self.corpus
        # A glossary helps the offline hash encoder. With multilingual embeddings
        # it displaced exact matches in the paired tuning experiment.
        if expand is None:
            expand = c.db.settings.encoder == "features"
        allowed = {
            key: f
            for key, f in c.fragments.items()
            if f.path.startswith(prefix) and (not kind or f.kind == kind)
        }
        warnings: list[str] = []
        channels: dict[str, list[str]] = {}
        symbols = exact_symbols(c, question)
        if selected:
            symbols.insert(0, c.node(selected))
        exact: dict[str, None] = {}
        for symbol in symbols:
            frag = c.definition_chunk(symbol)
            if frag and frag.id in allowed:
                exact[frag.id] = None
        for path in PATH.findall(question):
            for item in c.file_chunks.get(path, ())[:2]:
                if item.id in allowed:
                    exact[item.id] = None
        terms = query_terms(question, expand=expand)
        if variant != "B1":
            channels["exact"] = list(exact)[:10]
            channels["lexical"] = self._lexical(allowed, question, terms, prefix, kind)
        if variant != "B0":
            if (
                self.encoder
                and "vector" in c.snapshot.manifest["channels"]
                and c.snapshot.manifest["versions"]["encoder"] == c.db.settings.versions["encoder"]
            ):
                try:
                    channels["vector"] = self._vector(question, allowed, prefix, kind)
                except Exception:
                    warnings.append("VECTOR_UNAVAILABLE")
            else:
                warnings.append("VECTOR_UNAVAILABLE")
        k = c.db.settings.rrf_k
        merged = rrf(channels, allowed, k)
        audit: dict[str, Any] = {
            "variant": variant,
            "ranking_version": RANKING_VERSION,
            "channels": channels,
            "terms": terms,
            "rrf_k": k,
            "expanded": variant != "B1"
            and expand
            and russian(question)
            and terms != query_terms(question, expand=False),
        }
        audit["fusion"] = [{"id": key, "score": score} for key, score in merged]
        if variant != "B1":
            # Keep raw RRF positions reproducible. A second, inspectable pass distinguishes
            # implementations from tests, examples and generated interface declarations.
            requested = (
                "test"
                if mode == "ask" and re.search(r"\b(?:test[s_]*\w*|тест\w*)", question, re.I)
                else "documentation"
                if re.search(r"\b(?:doc[s_]*\w*|readme|докум\w*)", question, re.I)
                else "implementation"
            )
            strengths = explicit_names(c, question)
            strong = {key for key, v in strengths.items() if v >= 2}
            paths = set(PATH.findall(question))
            semantic_positions = {key: i for i, key in enumerate(channels.get("vector", []), 1)}
            # RRF treats a token repeated in boilerplate as another vote. For cross-language
            # search reserve a larger contribution for high vector *ranks*, never raw scores.
            semantic = c.db.settings.encoder == "qwen" and bool(semantic_positions)
            terms_set = set(terms)
            literal = [
                value.casefold()
                for value in re.findall(r"[\x60\"«]([^\x60\"»\r\n]{3,160})[\x60\"»]", question)
            ]

            def priority(pair: tuple[str, float]) -> float:
                frag = allowed[pair[0]]
                rank = pair[1]
                if semantic and pair[0] in semantic_positions:
                    rank += 0.19 / (semantic_positions[pair[0]] + 2)
                if any(text in frag.body.casefold() for text in literal):
                    rank += 0.08
                if frag.path in paths:
                    rank += 0.085
                if frag.node_id:
                    node = c.node(frag.node_id)
                    if node.meta.get("overload"):
                        rank *= 0.35
                    if node.name.startswith("test_") and requested == "test":
                        rank += 0.005
                    if any(term in node.name.lower().split("_") for term in terms_set):
                        rank += 0.004
                if frag.role == requested:
                    rank *= 1.32
                elif frag.role in {"test", "example", "stub"}:
                    rank *= 0.85 if mode in {"impact", "plan"} else 0.63
                if pair[0] in channels["exact"]:
                    if frag.node_id in strong or (selected and frag.node_id == selected):
                        rank += 0.031 * strengths.get(frag.node_id or "", 3)
                    elif not semantic:
                        rank += 0.017
                if frag.kind in {"method", "function"}:
                    rank *= 1.08
                return rank

            merged.sort(key=priority, reverse=True)
            audit["priority"] = {
                "role": requested,
                "strong": sorted(strong),
                "semantic": semantic,
                "order": [key for key, _ in merged],
            }
        items = [allowed[key] for key, _ in merged]
        if variant in {"B3", "B4"}:
            seeds = _seeds(allowed, merged, selected)
            channels["graph"], audit["graph"] = self._graph(seeds, mode, allowed)
            # The graph expands the fused search. Do not count a hit twice just
            # because it was reachable from another seed.
            by_id = {f.id: f for f in items}
            anchors = {f.id for f in items[:3]}
            for i, key in enumerate(channels["graph"]):
                if key in anchors:
                    continue
                position = 3 + 2 * i
                if key in by_id:
                    old = items.index(by_id[key])
                    if old <= position:
                        continue
                    items.pop(old)
                items.insert(position, allowed[key])
        if self.reranker and items:
            start = time.monotonic()
            top = items[:20]
            try:
                scores = self.reranker.scores(question, [item.model_input for item in top])
                if len(scores) != len(top) or not all(math.isfinite(s) for s in scores):
                    raise ValueError
                items[:20] = [
                    item for item, _ in sorted(zip(top, scores, strict=True), key=lambda p: -p[1])
                ]
                audit["rerank"] = {item.id: score for item, score in zip(top, scores, strict=True)}
            except Exception:
                warnings.append("RERANKER_UNAVAILABLE")
            audit["rerank_ms"] = round(1000 * (time.monotonic() - start))
        if selected and variant != "B1":
            items.sort(key=lambda f: f.node_id != selected)
        # Hashed features alone cannot establish that an otherwise unknown term exists.
        if (
            variant != "B1"
            and c.db.settings.encoder == "features"
            and not channels.get("lexical")
            and not channels.get("exact")
            and not selected
        ):
            items = []
        audit.update(
            ranked=[item.id for item in items], duration_ms=round((time.monotonic() - t0) * 1000)
        )
        count(candidates=len(items), channels=len(channels), warnings=len(warnings))
        return Search(items, audit, warnings)


def _seeds(
    fragments: dict[str, Fragment], ranking: Iterable[tuple[str, float]], selected: str | None
) -> list[str]:
    result = [selected] if selected else []
    for key, _ in ranking:
        node = fragments[key].node_id
        if node and node not in result:
            result.append(node)
        if len(result) >= 5:
            break
    return result
