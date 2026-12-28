from __future__ import annotations

import tomllib
from collections import Counter

from repomind.analysis.parser import Symbol
from repomind.search.corpus import Corpus, Data
from repomind.search.graph import module_graph
from repomind.store.blobs import read_lines


def _purpose(c: Corpus) -> Data | None:
    readmes = sorted(
        (p for p in c.files if p.rsplit("/", 1)[-1].lower().startswith("readme.")),
        key=lambda p: (p.count("/"), len(p), p),
    )
    for path in readmes[:2]:
        rows = read_lines(c.store, c.file(path))
        for i, row in enumerate(rows[:80]):
            line = row.strip()
            if len(line) < 28 or not line[0].isalpha() or "http://" in line or "https://" in line:
                continue
            end = i + 1
            while (
                end < min(i + 6, len(rows))
                and rows[end].strip()
                and not rows[end].startswith(("#", "..", "<"))
            ):
                end += 1
            return {**c.location(path, i + 1, end), "text": " ".join(rows[i:end])[:740]}
    for path in c.files:
        if path.rsplit("/", 1)[-1] != "pyproject.toml":
            continue
        rows = read_lines(c.store, c.file(path))
        for i, row in enumerate(rows, 1):
            if row.strip().startswith("description") and "=" in row:
                return {**c.location(path, i, i), "text": row.split("=", 1)[-1].strip(" '\"")[:640]}
    return None


def _scripts(c: Corpus) -> list[Data]:
    points = []
    for path, file in c.files.items():
        if not path.endswith("pyproject.toml") or file.role != "configuration":
            continue
        rows = read_lines(c.store, file)
        try:
            config = tomllib.loads("\n".join(rows))
            scripts = config.get("project", {}).get("scripts", {})
            if not isinstance(scripts, dict):
                continue
        except (ValueError, TypeError, AttributeError, RecursionError):
            continue
        for key, value in scripts.items():
            if not isinstance(value, str):
                continue
            targets = c.resolve(value.replace(":", "."))
            if len(targets) == 1:
                points.append({**c.definition(targets[0]), "entry_kind": "cli", "command": key})
            else:
                index = next((i for i, line in enumerate(rows, 1) if value in line), None)
                if index:
                    points.append(
                        {
                            **c.location(path, index, index),
                            "entry_kind": "cli",
                            "label": value,
                            "command": key,
                        }
                    )
    return points


def overview(c: Corpus) -> Data:
    # A scoped import can intentionally consist of examples, tests or interface stubs.
    # Still show their relationships while keeping each role visible in the overview.
    roles = {c.file(n.path).role for n in c.nodes.values() if n.kind == "module"}
    primary = next(
        (role for role in ("implementation", "example", "stub", "test") if role in roles),
        "implementation",
    )
    counts: Counter[str] = Counter()
    for edges in c.outgoing.values():
        for edge in edges:
            if edge.type not in {"contains", "tests"} and c.files[edge.path].role == primary:
                counts[edge.path] += 1
                counts[c.node(edge.target).path] += 2
    modules = [s for s in c.nodes.values() if s.kind == "module" and c.file(s.path).role == primary]
    modules.sort(key=lambda s: (-counts[s.path], s.path))
    public = []
    executable = []
    entry_candidates = []
    for node in c.nodes.values():
        if c.file(node.path).role != primary:
            continue
        if node.meta.get("executable"):
            line = node.meta.get("entry_line", 1)
            executable.append(
                {
                    **c.definition(node),
                    **c.location(node.path, line, min(line + 3, node.end_line)),
                    "entry_kind": "executable",
                }
            )
        if node.kind == "module" and node.path.endswith("__init__.py"):
            for edge in c.outgoing.get(node.id, []):
                target = c.node(edge.target)
                if (
                    edge.type == "imports"
                    and not target.name.startswith("_")
                    and target.kind in {"function", "class"}
                ):
                    public.append(
                        {
                            **c.definition(target),
                            "entry_kind": "public_api" if primary == "implementation" else primary,
                            "export": c.site(edge),
                        }
                    )
        if node.kind in {"function", "method"} and (
            node.name in {"__call__", "main", "run", "start", "create_app", "cli"}
            or not node.name.startswith("_")
        ):
            entry_candidates.append(node)

    def importance(node: Symbol) -> tuple[int, int, str]:
        priority = 0 if node.name in {"__call__", "main", "create_app", "cli"} else 1
        return priority, -sum(e.type == "calls" for e in c.outgoing.get(node.id, [])), node.qualname

    entry_candidates.sort(key=importance)
    points = [*_scripts(c), *executable, *public[:6]]
    for node in entry_candidates:
        if len(points) >= 10:
            break
        if not any(n.get("id") == node.id for n in points):
            points.append({**c.definition(node), "entry_kind": "callable"})
    route: list[Data] = []
    for origin in entry_candidates[:30]:
        seen = {origin.id}
        path: list[Data] = []
        key = origin.id
        while len(path) < 4:
            edges = [
                e for e in c.outgoing.get(key, []) if e.type == "calls" and e.target not in seen
            ]
            if not edges:
                break
            next_edge = max(
                edges,
                key=lambda edge: (
                    edge.resolution == "resolved",
                    sum(e.type == "calls" for e in c.outgoing.get(edge.target, ())),
                ),
            )
            path.append(
                {
                    **c.relation(next_edge),
                    "from": c.node(key).qualname,
                    "to": c.node(next_edge.target).qualname,
                }
            )
            key = next_edge.target
            seen.add(key)
        if len(path) > len(route):
            route = path
        if len(route) >= 3:
            break
    return {
        "purpose": _purpose(c),
        "modules": [
            {**c.definition(m), "doc": m.doc[:300], "connections": counts[m.path]}
            for m in modules[:7]
        ],
        "packages": sorted({m.qualname.rsplit(".", 1)[0] for m in modules if "." in m.qualname}),
        "entry_points": points[:12],
        "route": route,
        "roles": dict(Counter(file.role for file in c.files.values())),
        "languages": dict(Counter(file.language for file in c.files.values())),
        "coverage": c.snapshot.manifest["coverage"],
        "limits": c.snapshot.manifest["warnings"],
        "graph": module_graph(c, modules[:7]),
        "test_files": sum(file.role == "test" for file in c.files.values()),
    }
