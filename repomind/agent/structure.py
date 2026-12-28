"""Select the concrete dependency boundaries requested in an architecture question."""

from __future__ import annotations

import re
from collections import defaultdict

from repomind.agent.findings import Findings
from repomind.analysis.conditions import guard_labels
from repomind.analysis.linker import Edge, Unknown
from repomind.analysis.parser import Symbol
from repomind.search.corpus import Corpus
from repomind.search.lexicon import lexemes, query_terms
from repomind.search.overview import overview


def _import_for(c: Corpus, module: Symbol, edge: Edge) -> Edge | None:
    target = c.node(edge.target)
    for dependency in c.outgoing[module.id]:
        if dependency.type != "imports":
            continue
        imported = c.node(dependency.target)
        if imported == target or (imported.kind == "module" and target.path == imported.path):
            return dependency
    return None


def _field_uses(c: Corpus, edge: Edge) -> list[Unknown]:
    """A class may store an implementation in a configurable, overridable attribute."""
    owner = c.node(edge.source)
    if owner.kind != "class" or edge.type != "references":
        return []
    names = {
        n.name
        for n in c.by_path[owner.path]
        if n.kind == "variable"
        and n.parent_id == owner.id
        and n.start_line <= edge.start_line <= n.end_line
    }
    if not names:
        return []
    return [
        ref
        for member in c.by_path[owner.path]
        if member.parent_id == owner.id
        for ref in c.unknown.get(member.id, ())
        if ref.type == "calls"
        and ref.expression
        in {f"{receiver}.{name}" for name in names for receiver in ("self", "cls")}
    ]


def _select(f: Findings, modules: dict[str, Symbol]) -> list[Edge]:
    c = f.c
    words = set(query_terms(f.intent.question))
    literals = set(re.findall(r"\w+", f.intent.question))
    mentioned = {m.path for m in modules.values() if m.name.lower() in words}
    named = {
        n.id
        for n in c.nodes.values()
        if n.kind == "class" and n.path in modules and n.name in literals
    }
    if not named and len(mentioned) < 2:
        return []
    imported: set[tuple[str, str]] = set()
    for module in modules.values():
        for link in c.outgoing[module.id]:
            if link.type == "imports":
                dep = c.node(link.target)
                imported.add((module.path, dep.path if dep.kind == "module" else dep.id))
    votes: dict[tuple[str, str], list[tuple[int, Edge]]] = defaultdict(list)
    for src, links in c.outgoing.items():
        owner = c.node(src)
        if owner.path not in modules or (src not in named and owner.path not in mentioned):
            continue
        for edge in links:
            if edge.type not in {"inherits", "references", "calls", "decorated_by"}:
                continue
            dst = c.node(edge.target)
            if (
                dst.path not in modules
                or dst.path == owner.path
                or dst.kind not in {"class", "function", "method"}
            ):
                continue
            if src not in named and dst.path not in mentioned:
                continue
            score = 8 * (src in named) + 2 * (dst.kind == "class") + 3 * (edge.type == "calls")
            score += 3 * len(words.intersection(lexemes(dst.name))) + 6 * (edge.type == "inherits")
            score += 2 * len(words.intersection(lexemes(owner.name)))
            score += 2 * (edge.resolution == "resolved") + (not owner.name.startswith("_"))
            score += 2 * (owner.kind == "function") - 4 * (owner.kind == "module")
            score += 4 * ((owner.path, dst.id) in imported or (owner.path, dst.path) in imported)
            votes[owner.path, dst.path].append((score, edge))
    best = [
        sorted(group, key=lambda p: (-p[0], p[1].start_line, p[1].id))[0]
        for group in votes.values()
    ]
    ordered = sorted(best, key=lambda p: (-p[0], p[1].path, p[1].start_line))
    result: list[Edge] = []
    pairs: set[frozenset[str]] = set()
    for _, edge in ordered:
        dst = c.node(edge.target)
        pair = frozenset([edge.path, dst.path])
        if pair in pairs:
            continue
        if (
            len(result) >= 2
            and owner_is_package(edge.path)
            and not re.search(
                r"__init__|re[- ]?export|top[ -]level|реэкспорт|публичн", f.intent.question, re.I
            )
        ):
            continue
        if (
            named
            and len(result) >= 2
            and edge.type != "inherits"
            and not words.intersection(lexemes(dst.name))
            and dst.path not in mentioned
        ):
            continue
        result.append(edge)
        pairs.add(pair)
        if len(result) >= 3:
            break
    return result


def owner_is_package(path: str) -> bool:
    return path.rsplit("/", 1)[-1] in {"__init__.py", "__init__.pyi"}


def _usage(c: Corpus, owner: Symbol, edge: Edge, start: int, end: int) -> str:
    """Keep actual assignments, managers and neighboring uses of the same symbol."""
    if edge.type == "inherits":
        return owner.signature
    if owner.kind == "class":
        field = next(
            (
                node
                for node in c.by_path[owner.path]
                if node.kind == "variable"
                and node.parent_id == owner.id
                and node.start_line <= edge.start_line <= node.end_line
            ),
            None,
        )
        return field.signature if field else edge.expression
    facts = []
    receiver = ""
    for op in owner.meta.get("actions", ()):
        if op["line"] < start or op["end"] > end:
            continue
        expression = op["text"]
        if edge.expression not in expression and not (receiver and receiver + "." in expression):
            continue
        guards = [guard for guard in op["guards"] if start <= guard["line"] <= guard["end"] <= end]
        if guards:
            expression = " · ".join(guard_labels(guards)) + " → " + expression
        facts.append(expression)
        if op["kind"] == "with" and " as " in op["text"]:
            receiver = op["text"].rsplit(" as ", 1)[-1]
    return " → ".join(facts[:3]) or edge.expression


def boundaries(f: Findings) -> bool:
    c = f.c
    modules = {
        n.path: n
        for n in c.nodes.values()
        if n.kind == "module" and c.file(n.path).role == "implementation"
    }
    selected = _select(f, modules)
    if not selected:
        return False
    f.tools.invoke(
        "neighbors",
        node_id=selected[0].source,
        direction="out",
        depth=1,
        types=["inherits", "calls", "references", "decorated_by"],
    )
    graph = []
    dynamic = []
    verbs = {
        "calls": f.say("место вызова", "call site"),
        "references": f.say("ссылка на объект", "reference"),
        "inherits": f.say("наследование", "inheritance"),
        "decorated_by": f.say("декоратор", "decorator"),
    }
    for edge in selected:
        owner, dst = c.node(edge.source), c.node(edge.target)
        source, target = modules[owner.path], modules[dst.path]
        if not f.selected:
            f.selected = owner.id
        location = c.site(edge)
        start = max(owner.start_line, location["start_line"] - 2)
        end = min(owner.end_line, location["end_line"] + 2)
        ids = [f.book.add(c, owner.path, start, end, purpose="boundary"), f.book.definition(c, dst)]
        if imported := _import_for(c, source, edge):
            ids.append(f.site(imported))
            graph.append(imported)
        graph.append(edge)
        detail = _usage(c, owner, edge, start, end)
        if len(detail) > 370 or "\n" in detail:
            detail = edge.expression
        statement = f"{owner.qualname} → {dst.qualname} ({verbs[edge.type]})."
        if detail and detail not in {edge.expression, dst.name}:
            statement += f" {detail}."
        f.hint(
            f"{owner.qualname} → {dst.qualname} ({edge.type}, {edge.resolution}) | {detail}", ids
        )
        f.add(
            statement,
            ids,
            group=f"{source.qualname} → {target.qualname}"[:120],
            kind="inference" if edge.resolution == "candidate" else "fact",
            priority=4,
        )
        for ref in _field_uses(c, edge)[:1]:
            dynamic.append(ref)
            method = f.book.definition(c, c.node(ref.source))
            site = f.book.from_location(c.site(ref), purpose="dispatch")
            if not site or not ids[0]:
                f.partial = True
                continue
            usage = [ids[0], *f.book.related_lines([method, site] if method else [site])]
            f.hint(f"{c.node(ref.source).qualname} uses overridable {ref.expression}", usage)
            f.add(
                f.say(
                    f"В {c.node(ref.source).qualname} используется {ref.expression}. При переопределении поля реализация может отличаться.",
                    f"{c.node(ref.source).qualname} uses {ref.expression}. An overridden attribute can select another implementation.",
                ),
                usage,
                kind="inference",
                priority=2,
            )
    f.book.diagram(graph, unknown=dynamic)
    f.limit(
        "Показаны связи упомянутых компонентов. Общая карта доступна в обзоре.",
        "These links cover the requested components. See Overview for the project map.",
    )
    return True


def architecture(f: Findings) -> None:
    if boundaries(f):
        return
    c = f.c
    data = overview(c)
    if description := data["purpose"]:
        f.add(
            f.say("Описание проекта в документации", "Project description from the documentation")
            + " — "
            + description["text"],
            [f.book.from_location(description)],
        )
    modules = data["modules"]
    if modules:
        f.add(
            f.say(
                "Основные модули по числу статических связей",
                "Central modules by static references",
            )
            + " — "
            + ", ".join(m["label"] for m in modules)
            + ".",
            [f.book.from_location(m) for m in modules],
        )
    for point in data["entry_points"][:3]:
        f.add(
            f.say(
                f"Точка входа — {point['label']} в {point['path']}.",
                f"Entry point — {point['label']} in {point['path']}.",
            ),
            [f.book.from_location(point)],
        )
    edges = []
    for group in data["graph"]["edges"][:6]:
        edge = next((e for rows in c.outgoing.values() for e in rows if e.id == group["id"]), None)
        if edge:
            edges.append(edge)
            if len(edges) <= 2:
                f.add(
                    f"{c.node(edge.source).qualname} → {c.node(edge.target).qualname} ({edge.type}).",
                    [f.site(edge)],
                )
    if edges:
        f.book.diagram(edges)
