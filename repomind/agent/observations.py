"""Read the actual operation, its conditions and nearby checks from the stored syntax tree."""

from __future__ import annotations

import re

from repomind.analysis.conditions import guard_labels
from repomind.analysis.linker import Edge, Unknown
from repomind.analysis.parser import Symbol
from repomind.search.corpus import Corpus, Data


def operation(owner: Symbol, ref: Edge | Unknown) -> Data | None:
    return next(
        (
            action
            for action in owner.meta.get("actions", ())
            if action["line"] <= ref.start_line <= ref.end_line <= action["end"]
            and ref.expression in action["text"]
        ),
        None,
    )


def excerpt(owner: Symbol, ref: Edge | Unknown, record: Data) -> str:
    """Select an assignment or full call; avoid inferring an argument from a partial range."""
    current = operation(owner, ref)
    lo, hi = int(record["start_line"]), int(record["end_line"])
    if current and lo <= current["line"] <= current["end"] <= hi:
        return str(current["text"])
    if lo <= ref.start_line <= ref.end_line <= hi and ref.start_line == ref.end_line:
        line = str(record["text"]).split("\n")[ref.start_line - lo].strip()
        if ref.expression in line and len(line) <= 144 and "#" not in line:
            return line
    return ref.expression


def describe_use(owner: Symbol, ref: Edge | Unknown, record: Data) -> str:
    """Show the branch and value passed at a site. Never turn a candidate into a resolved edge."""
    op = excerpt(owner, ref, record)
    if ref.guards and all(
        record["start_line"] <= g["line"] <= g["end"] <= record["end_line"]
        and not g.get("outer_omitted")
        for g in ref.guards
    ):
        op = " · ".join(guard_labels(ref.guards)) + " → " + op
    return op


def handlers(owner: Symbol, ref: Edge, record: Data) -> list[str]:
    """Nearby exception clauses are review sites, not a proof of runtime propagation."""
    catches = [
        ctrl
        for ctrl in owner.meta.get("control", ())
        if ctrl["kind"] == "except"
        and ref.end_line < ctrl["line"] <= ctrl["end"] <= record["end_line"]
        and ctrl["text"]
    ]
    snippets = []
    for mark in catches[:2]:
        body = next(
            (
                op["text"]
                for op in owner.meta.get("actions", ())
                if mark["line"] <= op["line"] <= op["end"] <= record["end_line"]
                and mark in op["guards"]
            ),
            "",
        )
        snippets.append(f"except {mark['text']}" + (f" → {body}" if body else ""))
    return snippets


def test_checks(c: Corpus, test: Data) -> list[str]:
    """Capture calls, checked values and decorators, including nested test callbacks."""
    loc = test["site"]
    lo, hi, name = loc["start_line"], loc["end_line"], test.get("via")
    checks: list[tuple[int, int, str]] = []
    for node in c.by_path[loc["path"]]:
        if not lo <= node.start_line <= hi:
            continue
        for deco in node.decorators:
            if (
                name
                and (re.search(rf"\b{re.escape(name)}\b", deco) or ".parametrize(" in deco)
                and node.meta.get("def_line", hi + 1) <= hi
            ):
                checks.append((3, node.start_line, "@" + deco))
        for op in node.meta.get("actions", ()):
            if not lo <= op["line"] <= op["end"] <= hi:
                continue
            value = op["text"]
            if len(value) > 160:
                continue
            rank = 0
            if (
                op["kind"] == "assert" and not re.fullmatch(r"assert not \w+\.exception", value)
            ) or (op["kind"] == "with" and re.search(r"\.raises\(|assertRaises\(", value)):
                rank = 4
            elif name and re.search(rf"\b{re.escape(name)}\b", value):
                rank = 3
            elif op["kind"] == "assign" and "(" in value:
                rank = 1
            if rank:
                checks.append((rank, op["line"], value))
    # Limit duplicates and prefer input values accompanying a checked output.
    selected = []
    seen = set()
    length = 0
    for _, line, value in sorted(checks, key=lambda x: (-x[0], x[1])):
        if value in seen or length + len(value) > 325:
            continue
        selected.append((line, value))
        seen.add(value)
        length += len(value)
        if len(selected) == 5:
            break
    return [v for _, v in sorted(selected)]
