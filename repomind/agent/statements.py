"""Choose short, concrete operations for the read-only, extractive answer."""

from __future__ import annotations

import re
from collections.abc import Iterable

from repomind.analysis.conditions import guard_labels
from repomind.analysis.parser import Symbol
from repomind.search.corpus import Data
from repomind.search.lexicon import lexemes, query_terms

# Priorities break ties when several operations involve the same parameter.
_PRIORITY = {"return": 4, "raise": 3, "continue": 3, "break": 3, "yield": 3, "assign": 2, "call": 1}
_TECHNICAL = {
    r"standard error|\bstderr\b|стандартн\w* (?:поток )?ошиб": "stderr err",
    r"standard (?:out|output)|\bstdout\b|стандартн\w* вывод": "stdout",
    r"standard (?:in|input)|\bstdin\b|стандартн\w* ввод": "stdin",
    r"по умолчанию|\bdefault\b": "default",
    r"has not passed|not specified|is missing|не (?:передан|задан|указан)": "none",
    r"\b(?:bytes|binary)\b|байт|двоичн": "bytes bytearray binary",
}


def _terms(text: str) -> set[str]:
    return {word for word in lexemes(text) if len(word) > 1}


def _opposites(a: Data, b: Data) -> bool:
    if not a["guards"] or not b["guards"]:
        return False
    left, right = a["guards"][-1], b["guards"][-1]
    return bool(
        left["line"] == right["line"]
        and left["text"] == right["text"]
        and {left["kind"], right["kind"]} == {"if", "else"}
    )


def select_operations(node: Symbol, question: str, limit: int = 3) -> list[Data]:
    """Highlight statements mentioning the question, preserving their source order."""
    words = set(query_terms(question)) | set(re.findall(r"\b\d+\b", question))
    words.difference_update(_terms(node.name))
    for pattern, aliases in _TECHNICAL.items():
        if re.search(pattern, question, re.I):
            words.update(aliases.split())
    ranked = []
    for item in node.meta.get("actions", ()):
        kind = item["kind"]
        if kind not in _PRIORITY or (item.get("guards") and item["guards"][0].get("outer_omitted")):
            continue
        direct = _terms(item["text"]) & words
        guards = item["guards"]
        positive = [mark["text"] for mark in guards if mark["kind"] not in {"else", "for", "while"}]
        branch = _terms(" ".join(positive)) & words
        # A long if/elif cascade should not rank every following else above the actual match.
        relevant = bool(direct or branch)
        if not relevant and kind not in {"return", "raise", "continue", "break", "yield"}:
            continue
        score = _PRIORITY[kind] + 6 * len(direct) + 7 * len(branch)
        if kind in {"return", "raise", "continue", "break"} and guards:
            score += 4 * len(_terms(guards[-1]["text"]) & words)
            if kind == "continue" and "default" in words and guards[-1]["kind"] == "else":
                score += 9
        if any(term in item["text"].lower() for term in words if len(term) >= 5):
            score += 1
        if guards:
            score += 1
        ranked.append((-score, item["line"], item))
    if not ranked:
        return []
    anchor = max(ranked, key=lambda row: -row[0])[2]
    selected = []
    deferred = []
    seen = set()
    paths = set()
    for _, _, item in sorted(
        ranked, key=lambda x: (x[2] is not anchor, not _opposites(anchor, x[2]), x[0], x[1])
    ):
        key = (item["text"], tuple(dict.fromkeys(guard_labels(item["guards"]))))
        if key in seen:
            continue
        seen.add(key)
        if key[1] and key[1] in paths:
            deferred.append(item)
            continue
        paths.add(key[1])
        selected.append(item)
        if len(selected) >= limit:
            break
    return sorted((selected + deferred)[:limit], key=lambda op: op["line"])


def action_ranges(item: Data) -> Iterable[tuple[int, int]]:
    """Include the branch and statement, never a long, unrelated intervening block."""
    parts = [(g["line"], g["end"]) for g in item["guards"]]
    parts.append((item["line"], item["end"]))
    first, last = sorted(parts)[0]
    for start, end in sorted(parts)[1:]:
        if start - last <= 3 and end - first < 24:
            last = max(end, last)
        else:
            yield first, last
            first, last = start, end
    yield first, last


def description(item: Data, ru: bool) -> str:
    location = f"Строка {item['line']}" if ru else f"Line {item['line']}"
    expressions = " · ".join(dict.fromkeys(guard_labels(item["guards"])))
    if expressions:
        prefix = f"Ветка {expressions}" if ru else f"Branch {expressions}"
        return f"{prefix} → {item['text']}."
    return f"{location} — {item['text']}."
