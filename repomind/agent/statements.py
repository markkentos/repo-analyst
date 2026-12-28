"""Choose short, concrete operations for the read-only, extractive answer."""

from __future__ import annotations

import re
from collections.abc import Iterable

from repomind.analysis.conditions import guard_labels
from repomind.analysis.parser import Symbol
from repomind.search.corpus import Corpus, Data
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
    r"invalid|reject|отклон|исключен|запрет": "raise error",
    r"обреза|нормализ|normaliz|whitespace": "strip lower",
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
        # A small procedure with no explicit return is entirely about its side effects.
        short = [
            op
            for op in node.meta.get("actions", ())
            if op["kind"] in {"assign", "call"}
            and not any(g.get("outer_omitted") for g in op["guards"])
        ]
        return short if len(short) <= limit else []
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
    if limit > 1:
        # The result of a branch may be stored in a local, then assigned back to the caller's object.
        # Keep that write visible instead of another branch assigning the same local.
        assignment = re.match(r"^(\w+)\s*=\s*", anchor["text"])
        if assignment and anchor["guards"]:
            local = re.escape(assignment[1])
            writes = [
                op
                for op in node.meta.get("actions", ())
                if 0 < op["line"] - anchor["end"] <= 8
                and not op["guards"]
                and re.fullmatch(rf"(?:(?:[\w.]+\.|\w+\[).* = |return ){local}", op["text"])
            ]
            if writes and writes[0] not in selected:
                selected = [*selected[: limit - 1], writes[0]]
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


def loop_return(item: Data) -> bool:
    return item["kind"] == "return" and any(mark["kind"] == "for" for mark in item["guards"])


def _continue(item: Data, ru: bool) -> str:
    parts = []
    for guard in item["guards"]:
        if guard["kind"] != "else":
            continue
        # If the first operand is false the remaining conjunction cannot pass.
        # Do not simplify disjunctions or compound expressions in general.
        present = re.fullmatch(r"(\w+) is not None(?: and .+)?", guard["text"])
        if present and not re.search(r"\b(?:or|if|else)\b", guard["text"]):
            parts.append(
                f"При {present[1]} is None проверка «{guard['text']}» ложна."
                if ru
                else f"When {present[1]} is None, the check “{guard['text']}” is false."
            )
    parts.append(
        "В этой ветке цикл переходит к следующей итерации."
        if ru
        else "This branch restarts the loop at the next iteration."
    )
    return " ".join(parts)


def description(item: Data, ru: bool) -> str:
    location = f"Строка {item['line']}" if ru else f"Line {item['line']}"
    expressions = " · ".join(dict.fromkeys(guard_labels(item["guards"])))
    if expressions:
        prefix = f"Ветка {expressions}" if ru else f"Branch {expressions}"
        if item["kind"] == "continue":
            return f"{prefix} → continue. {_continue(item, ru)}"
        if loop_return(item):
            effect = (
                "Функция возвращает результат на первой итерации, дошедшей до этой ветки."
                if ru
                else "The function returns on the first iteration that reaches this branch."
            )
            return f"{prefix} → {item['text']}. {effect}"
        return f"{prefix} → {item['text']}."
    return f"{location} — {item['text']}."


def source_order(
    c: Corpus, loc: Data, edited: set[int], terms: set[str]
) -> tuple[str, list[str]] | None:
    """Choose one lexical scope and list relevant operations in source order.

    Nested definitions are independent. Never infer execution order across function boundaries.
    """
    lo, hi = loc["start_line"], loc["end_line"]
    options = []
    for symbol in c.by_path[loc["path"]]:
        if symbol.start_line > hi or symbol.end_line < lo:
            continue
        candidates: list[tuple[int, int, str]] = []
        for item in [*symbol.meta.get("actions", ()), *symbol.meta.get("control", ())]:
            start, end = item["line"], item["end"]
            if not lo <= start <= end <= hi:
                continue
            kind = item["kind"]
            value = str(item["text"])
            if not value or len(value) > 125:
                continue
            # The control list stores the return value separately. Use the complete statement.
            if "guards" not in item:
                if kind not in {"if", "while", "except"}:
                    continue
                value = f"{kind} {value}"
            elif kind == "raise" and len(value) > 60:
                # The exception class is enough for the ordered overview. Keep its long message
                # in the actual evidence instead of displacing subsequent operations.
                value = value.partition("(")[0] + "(…)"
            overlap = len(terms.intersection(lexemes(value)))
            changed = not edited.isdisjoint(range(start, end + 1))
            score = 6 * overlap + 5 * changed + 5 * (kind in {"yield", "with"})
            if not edited and kind == "call":
                # On the unchanged side of a pure insertion, retain the surrounding effects.
                score += 3
            if kind == "if" and changed:
                score += 1
            if edited:
                distance = min(abs(n - start) for n in edited)
                score += max(0, 5 - distance)
            candidates.append((score, start, value))
        if candidates:
            chosen = sorted(candidates, key=lambda a: (-a[0], a[1]))[:9]
            weight = sum(row[0] for row in chosen)
            options.append((weight, symbol, chosen))
    if not options:
        return None
    _, owner, steps = max(options, key=lambda value: value[0])
    sequence: list[str] = []
    for _, _, text in sorted(steps, key=lambda part: part[1]):
        if sum(map(len, sequence)) + len(text) > 390:
            continue
        sequence.append(text)
    if not sequence:
        return None
    return owner.qualname, sequence
