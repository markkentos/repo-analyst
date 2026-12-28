"""Choose short substantiated pieces of a call path, preserving receiver and data dependencies."""

from __future__ import annotations

import re

from repomind.agent.findings import Findings
from repomind.agent.observations import handlers, operation
from repomind.agent.statements import action_ranges
from repomind.analysis.conditions import guard_labels
from repomind.analysis.linker import Edge, Unknown
from repomind.analysis.parser import Symbol
from repomind.search.corpus import Data

_LOCAL = re.compile(r"^(\w+)(?:: [^=]+)? = ")
_MANAGER = re.compile(r"\bas (\w+)$")


def _bound(item: Data) -> str:
    matched = (
        _LOCAL.match(item["text"])
        if item["kind"] == "assign"
        else _MANAGER.search(item["text"])
        if item["kind"] == "with"
        else None
    )
    return matched[1] if matched else ""


def _receiver(owner: Symbol, ref: Unknown) -> Data | None:
    """Find a visible local used as a receiver. A different intervening write blocks the link."""
    root, dot, method = ref.expression.partition(".")
    if not dot or not root.isidentifier() or not method.isidentifier() or root in {"self", "cls"}:
        return None
    actions: list[Data] = owner.meta.get("actions", [])
    for action in reversed(actions):
        if not 0 < ref.start_line - action["end"] <= 16 or _bound(action) != root:
            continue
        if action["guards"] == ref.guards[: len(action["guards"])] and (
            action["kind"] == "with" or re.search(r" = (?:await )?[\w.]+\(", action["text"])
        ):
            return action
        break
    return None


def boundary_priority(owner: Symbol, ref: Unknown) -> int:
    """Prefer a returned call or a selected implementation to incidental helper calls."""
    item = operation(owner, ref)
    if _receiver(owner, ref) and item and item["kind"] in {"assign", "return", "yield"}:
        return 6
    if (item and item["kind"] == "return") or ref.reason == "parameter" or feeds_result(owner, ref):
        return 5
    return 2


def feeds_result(parent: Symbol, ref: Unknown) -> bool:
    """A local receiving the result is returned soon afterwards, with no reassignment."""
    op = operation(parent, ref)
    if not op or not (name := _bound(op)):
        return False
    for later in parent.meta.get("actions", ()):
        if not 0 < later["line"] - op["end"] <= 8:
            continue
        if _bound(later) == name:
            break
        if later["kind"] == "return" and later["text"] == f"return {name}":
            return True
    return False


def _inputs(owner: Symbol, op: Data) -> list[Data]:
    """Look backwards only within the same lexical scope and guard prefix."""
    required = set(re.findall(r"\b\w+\b", op["text"]))
    seen = set()
    selected = []
    for part in reversed(owner.meta.get("actions", ())):
        if not 0 < op["line"] - part["end"] <= 16:
            continue
        name = _bound(part)
        if not name or name in seen or name not in required:
            continue
        seen.add(name)
        if part["guards"] != op["guards"][: len(part["guards"])]:
            continue
        if len(part["text"]) > 130 or (part["kind"] == "assign" and "(" not in part["text"]):
            continue
        required.update(re.findall(r"\b\w+\b", part["text"]))
        selected.append(part)
        if len(selected) == 2:
            break
    return list(reversed(selected))


def _mention(f: Findings, owner: Symbol, item: Data) -> tuple[str, list[str]] | None:
    if any(g.get("outer_omitted") for g in item["guards"]):
        return None
    spans = list(action_ranges(item))
    if any(hi - lo >= 120 for lo, hi in spans):
        return None
    text = " · ".join([*guard_labels(item["guards"]), item["text"]])
    if len(text) > 280:
        return None
    ids = []
    for lo, hi in spans:
        key = f.book.add(f.c, owner.path, lo, hi, purpose="flow")
        if not key:
            return None
        ids.append(key)
    return text, ids


def invocation(
    f: Findings, owner: Symbol, edge: Edge | Unknown, *, preparation: bool = False
) -> tuple[str, list[str]]:
    """Preserve the setup, adjacent context managers and a following return at a call site."""
    keys = f.book.edge_sources(edge)
    if not keys:
        return "", []
    item = operation(owner, edge)
    if not item:
        return edge.expression, keys
    parts = _inputs(owner, item) if preparation else []
    if isinstance(edge, Unknown) and (binding := _receiver(owner, edge)):
        parts.append(binding)
    line = item["line"]
    for action in reversed(owner.meta.get("actions", ())):
        if action["kind"] == "with" and action["end"] == line - 1:
            parts.append(action)
            line = action["line"]
            if item["line"] - line >= 3:
                break
    parts.append(item)
    if preparation and item["kind"] not in {"return", "raise"}:
        after = next(
            (a for a in owner.meta.get("actions", ()) if a["line"] == item["end"] + 1),
            None,
        )
        if after and after["kind"] == "return":
            parts.append(after)
    steps = []
    for part in sorted(parts, key=lambda a: a["line"]):
        if found := _mention(f, owner, part):
            value, refs = found
            if value not in steps:
                steps.append(value)
                keys.extend(refs)
        elif part is item:
            steps.append(edge.expression)
    return " → ".join(steps), f.book.related_lines(keys)


def call_detail(f: Findings, owner: Symbol, edge: Edge) -> tuple[str, list[str]]:
    """Retain the actual expression and local preparations when a chain crosses functions."""
    item = operation(owner, edge)
    ids = []
    steps = []
    if item:
        for part in _inputs(owner, item):
            if found := _mention(f, owner, part):
                value, keys = found
                ids.extend(keys)
                steps.append(value)
        if edge.start_line <= item["line"] and item["end"] <= edge.end_line:
            steps.append(item["text"])
        else:
            key = f.book.add(f.c, owner.path, item["line"], item["end"], purpose="call")
            if key:
                ids.append(key)
                steps.append(item["text"])
    if not steps:
        steps.append(edge.expression)
    result = " → ".join(steps)
    if edge.type == "calls" and any(
        mark["kind"] == "except" and 0 < mark["line"] - edge.end_line <= 4
        for mark in owner.meta.get("control", ())
    ):
        site = f.book.add(
            f.c,
            edge.path,
            edge.start_line,
            min(owner.end_line, edge.end_line + 4),
            purpose="handler",
        )
        if site and (clauses := handlers(owner, edge, f.book.records[site])):
            ids.append(site)
            result += " · " + " · ".join(clauses)
    if len(result) > 600:
        return edge.expression, []
    return result, ids


def terminal(f: Findings, owner: Symbol) -> None:
    """Describe conditional exits and assignments feeding a raised or returned value."""
    actions = owner.meta.get("actions", ())
    outcomes = [
        item
        for item in actions
        if item["kind"] in {"return", "raise"} and (item["guards"] or item["kind"] == "raise")
    ]
    if not outcomes:
        return
    uses: dict[str, int] = {}
    for item in outcomes[-2:]:
        identifiers = item["text"] + " " + " ".join(guard_labels(item["guards"]))
        for name in re.findall(r"(?<![\w.])\w+", identifiers):
            uses[name] = item["line"]
    branch_writes = [
        item
        for item in actions
        if item["kind"] == "assign" and item["guards"] and item["line"] < uses.get(_bound(item), 0)
    ]
    focus = [*branch_writes[-2:], *outcomes[-2:]]
    pieces = []
    keys: list[str] = []
    for item in sorted(focus, key=lambda a: a["line"]):
        if found := _mention(f, owner, item):
            text, ids = found
            if len(keys) + len(ids) > 14:
                break
            pieces.append(text)
            keys.extend(ids)
    if not pieces:
        return
    label = f.say("Условия выхода", "Exit conditions")
    message = owner.qualname + " — " + " | ".join(pieces) + "."
    keys = f.book.related_lines(keys)
    f.add(message, keys, group=label, priority=4 if branch_writes else 2)
    f.hint(message, keys)


def closure_steps(f: Findings, fn: Symbol, inner: Symbol, evidence: str | None) -> None:
    """Show how the factory configures and mutates objects inside the callback."""
    if not evidence:
        return
    lo = f.book.records[evidence]["start_line"]
    hi = f.book.records[evidence]["end_line"]
    actions = [
        item
        for parent in (fn, inner)
        for item in parent.meta.get("actions", ())
        if lo <= item["line"] <= item["end"] <= hi
        and len(item["text"]) <= 140
        and all(lo <= g["line"] <= g["end"] <= hi for g in item["guards"])
        and not any(g.get("outer_omitted") for g in item["guards"])
    ]
    selected = [
        item
        for item in actions
        if item["kind"] in {"delete", "call"}
        or item["line"] < inner.start_line
        or re.search(r"\.__\w+__\b|\.pop\(|\breversed\(|\b\w+ *= *\w+\(.*=", item["text"])
    ]
    parts: list[str] = []
    for item in sorted(selected, key=lambda op: op["line"]):
        value = " · ".join([*guard_labels(item["guards"]), item["text"]])
        if len(value) < 190 and sum(map(len, parts)) + len(value) <= 440:
            parts.append(value)
    if parts:
        detail = f"{fn.qualname} · {inner.name} — " + " → ".join(parts) + "."
        f.hint(detail, [evidence])
        f.add(detail, [evidence], group=f.say("Операции", "Operations"), priority=3)
