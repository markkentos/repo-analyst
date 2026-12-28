from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass

from repomind.analysis.linker import Edge
from repomind.analysis.parser import Symbol
from repomind.search.corpus import Corpus, Data

RELATIONS = ("calls", "tests", "inherits", "references", "decorated_by", "imports", "contains")
IMPACT = ("calls", "tests", "inherits", "references", "decorated_by", "imports")


@dataclass(slots=True)
class Walk:
    nodes: list[str]
    edges: list[Edge]
    paths: dict[str, list[Edge]]
    truncated: bool
    reason: str | None


def adjacent(
    corpus: Corpus, node: str, direction: str, types: tuple[str, ...]
) -> list[tuple[str, Edge]]:
    connected: list[tuple[str, Edge]] = []
    if direction in {"out", "both"}:
        connected.extend((e.target, e) for e in corpus.outgoing.get(node, ()) if e.type in types)
    if direction in {"in", "both"}:
        connected.extend((e.source, e) for e in corpus.incoming.get(node, ()) if e.type in types)
    return sorted(
        connected,
        key=lambda pair: (
            types.index(pair[1].type),
            pair[1].resolution != "resolved",
            pair[1].path,
            pair[1].start_line,
            pair[0],
        ),
    )


def walk(
    corpus: Corpus,
    roots: Iterable[str],
    direction: str = "out",
    depth: int = 2,
    types: tuple[str, ...] = RELATIONS,
    max_nodes: int = 25,
    max_edges: int = 40,
) -> Walk:
    ids = list(dict.fromkeys(roots))
    paths: dict[str, list[Edge]] = {key: [] for key in ids[:max_nodes]}
    queue = deque(paths)
    edges: dict[str, Edge] = {}
    reason = "nodes" if len(ids) > max_nodes else None
    while queue:
        node = queue.popleft()
        corpus.node(node)
        for neighbor, edge in adjacent(corpus, node, direction, types):
            if edge.id in edges:
                continue
            if len(paths[node]) >= depth:
                if neighbor not in paths:
                    reason = reason or "depth"
                continue
            if len(edges) >= max_edges:
                reason = "edges"
                break
            if neighbor not in paths:
                if len(paths) >= max_nodes:
                    reason = "nodes"
                    continue
                paths[neighbor] = [*paths[node], edge]
                queue.append(neighbor)
            edges[edge.id] = edge
        if reason == "edges":
            break
    return Walk(list(paths), list(edges.values()), paths, reason is not None, reason)


def trace_paths(
    corpus: Corpus,
    source: str,
    target: str,
    types: tuple[str, ...] = ("calls",),
    max_depth: int = 6,
) -> tuple[list[list[Edge]], bool]:
    corpus.node(source)
    corpus.node(target)
    found: list[list[Edge]] = []
    queue: deque[tuple[str, list[Edge], set[str]]] = deque([(source, [], {source})])
    visits = 0
    truncated = False
    while queue:
        current, path, seen = queue.popleft()
        if current == target:
            found.append(path)
            if len(found) == 3:
                return found, bool(queue) or truncated
            continue
        if len(path) >= min(max_depth, 6):
            truncated = True
            continue
        for neighbor, edge in adjacent(corpus, current, "out", types):
            if neighbor in seen:
                continue
            visits += 1
            if visits > 4000:
                return found, True
            queue.append((neighbor, [*path, edge], seen | {neighbor}))
    return found, truncated


def local_graph(
    corpus: Corpus, center: str, direction: str, depth: int, types: tuple[str, ...] = RELATIONS
) -> Data:
    limits = corpus.db.settings.limits
    result = walk(corpus, [center], direction, depth, types, limits.graph_nodes, limits.graph_edges)
    unknown = [
        corpus.unresolved(ref)
        for key in result.nodes
        for ref in corpus.unknown.get(key, ())
        if ref.type in types and ref.reason != "builtin"
    ]
    return {
        "snapshot_id": corpus.id,
        "sha": corpus.snapshot.sha,
        "center": center,
        "nodes": [corpus.definition(corpus.node(n)) for n in result.nodes],
        "edges": [corpus.relation(e) for e in result.edges],
        "truncated": result.truncated or len(unknown) > 20,
        "reason": result.reason or ("unresolved" if len(unknown) > 20 else None),
        "unresolved": unknown[:20],
    }


def module_graph(corpus: Corpus, modules: list[Symbol]) -> Data:
    """Aggregate only existing cross-module relations, retaining all original call sites."""
    by_path = {symbol.path: symbol for symbol in modules}
    groups: dict[tuple[str, str, str, str], list[Edge]] = defaultdict(list)
    for symbol in corpus.nodes.values():
        if symbol.path not in by_path:
            continue
        for edge in corpus.outgoing.get(symbol.id, ()):
            target = corpus.node(edge.target)
            if target.path != symbol.path and target.path in by_path:
                groups[
                    by_path[symbol.path].id, by_path[target.path].id, edge.type, edge.resolution
                ].append(edge)
    ordered = sorted(groups.items(), key=lambda g: (-len(g[1]), g[0]))
    return {
        "snapshot_id": corpus.id,
        "sha": corpus.snapshot.sha,
        "nodes": [corpus.definition(s) for s in modules],
        "edges": [
            {
                **corpus.relation(group[0]),
                "source": source,
                "target": target,
                "count": len(group),
                "members": [corpus.site(e) for e in group],
            }
            for (source, target, _, _), group in ordered[:40]
        ],
        "truncated": len(groups) > 40,
        "reason": "edges" if len(groups) > 40 else None,
        "unresolved": [],
    }


def related_tests(corpus: Corpus, node: Symbol, limit: int = 10) -> list[Data]:
    """Prefer a direct test reference, then one via a known caller."""
    results = []
    used = set()
    roots = [node.id]
    if node.kind in {"file", "module", "class"}:
        roots.extend(
            n.id for n in corpus.by_path[node.path] if n.parent_id == node.id or node.kind == "file"
        )
    for distance in (1, 2):
        next_roots = []
        for key in roots[:64]:
            for source, edge in adjacent(
                corpus, key, "in", ("tests", "calls", "references", "imports")
            ):
                known = corpus.node(source)
                if corpus.file(known.path).role != "test":
                    if edge.type == "calls":
                        next_roots.append(source)
                    continue
                if source in used:
                    continue
                used.add(source)
                results.append(
                    {
                        **corpus.definition(known),
                        "via": corpus.node(key).qualname,
                        "reason": "direct" if distance == 1 else "caller",
                        "site": corpus.site(edge),
                    }
                )
        roots = next_roots
        if len(results) >= limit:
            break
    results.sort(
        key=lambda t: (
            t["reason"] != "direct",
            t["kind"] not in {"method", "function"},
            t["path"],
            t["start_line"],
        )
    )
    return results[:limit]
