"""Separate expectations on repeated fixtures inside one test body."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations

from repomind.analysis.parser import Symbol
from repomind.search.corpus import Data

_SETUP = re.compile(r"(\w+) = ([\w.]+)\((.*)\)$")
_VALUE = re.compile(r"'([\w-]+)'|(?<![\w.])(\d+)(?![\w.])")
_RAISES = re.compile(r"\b(?:raises|assertRaises)\((?:[\w.]+\.)?(\w+)")
_TOGETHER = re.compile(r"\b(?:или|и|and|or)\b|/|,", re.I)


@dataclass(frozen=True)
class Case:
    statements: tuple[str, ...]
    inputs: frozenset[str]
    raises: frozenset[str]


def cases(node: Symbol, lo: int, hi: int) -> list[Case]:
    """Only pair complete, straight-line cases which reassign the same local."""
    if not node.name.startswith("test_") or node.meta.get("actions_truncated"):
        return []
    actions = [
        item for item in node.meta.get("actions", ()) if lo <= item["line"] <= item["end"] <= hi
    ]
    candidates: dict[tuple[str, str], list[int]] = defaultdict(list)
    for i, item in enumerate(actions):
        if not item["guards"] and (match := _SETUP.fullmatch(item["text"])):
            candidates[match[1], match[2]].append(i)
    groups = [(key, indices) for key, indices in candidates.items() if 2 <= len(indices) <= 5]
    if len(groups) != 1:
        return []
    (local, _), indices = groups[0]
    result = []
    for pos, end in zip(indices, [*indices[1:], len(actions)], strict=True):
        block = actions[pos:end]
        setup = _SETUP.fullmatch(block[0]["text"])
        assert setup is not None
        values = {a or b for a, b in _VALUE.findall(setup[3])}
        if not values or len(block) > 5 or any(item["guards"] for item in block):
            return []
        assertions = []
        exceptions = []
        for i, item in enumerate(block[1:], 1):
            if item["kind"] == "assert" and re.search(rf"\b{re.escape(local)}\b", item["text"]):
                assertions.append(item["text"])
            if (
                item["kind"] == "with"
                and (expected := _RAISES.search(item["text"]))
                and i + 1 < len(block)
                and re.search(rf"\b{re.escape(local)}\b", block[i + 1]["text"])
            ):
                exceptions.append(expected[1])
            if item["kind"] == "assign" and re.match(rf"{re.escape(local)}\s*=", item["text"]):
                return []
        if not assertions and not exceptions:
            return []
        result.append(
            Case(tuple(item["text"] for item in block), frozenset(values), frozenset(exceptions))
        )
    return result


def combines_expectations(text: str, items: list[Case]) -> bool:
    """Reject explicit claims sharing a specific expected exception across disjoint cases."""
    if len(items) < 2 or re.search(
        r"\b(?:respectively|separate|respectiv\w*|different|only|not|doesn.t|"
        r"соответственно|отдельн\w*|разны\w*|только|не)\b",
        text,
        re.I,
    ):
        return False
    for first, second in combinations(items, 2):
        different = first.raises ^ second.raises
        if not any(re.search(rf"\b{re.escape(error)}\b", text) for error in different):
            continue
        a = first.inputs - second.inputs
        b = second.inputs - first.inputs
        if not a or not b:
            continue
        for match in _TOGETHER.finditer(text):
            left = re.search(r"([\w-]+)$", text[: match.start()].rstrip(" '\x60\""))
            right = re.match(r"[\w-]+", text[match.end() :].lstrip(" '\x60\""))
            if (
                left
                and right
                and ((left[1] in a and right[0] in b) or (left[1] in b and right[0] in a))
            ):
                return True
    return False


def partitioned_checks(node: Symbol, loc: Data) -> str:
    items = cases(node, loc["start_line"], loc["end_line"])
    return " | ".join(" → ".join(item.statements) for item in items)
