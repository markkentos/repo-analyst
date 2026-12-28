"""Conservative checks for contradictions we can detect in the cited ranges."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import TYPE_CHECKING

from repomind.search.corpus import Data

if TYPE_CHECKING:
    from repomind.agent.evidence import EvidenceBook

_TEST = re.compile(r"\btest_[a-zA-Z0-9_]+\b")
_PATH = re.compile(r"(?<![\w./])((?:[\w-]+/)*[\w-]+\.pyi?)\b")
_LINE = re.compile(
    r"\b(?:line[s]?|строк(?:а|е|и|ах|у))\s+(\d{1,8})(?:\s*[-–—]\s*(\d{1,8}))?\b",
    re.I,
)
_IMPORT_BREAK = re.compile(
    r"(?:\bimports?\b|импорт\w*)(?:.{0,75})(?:\bbreak\b|\bfail\b|сломает\w*|перестан\w* работать)"
    r"|(?:\bbreak\b|\bfail\b|сломает\w*|нарушит\w*)(?:.{0,45})(?:\bimports?\b|импорт\w*)",
    re.I,
)
_NORMATIVE = re.compile(
    r"\b(?:according to|as (?:required|mandated|specified) by|(?:complies|conforms) (?:with|to)|"
    r"consistent with|per|following)\s+(?:the\s+)?(?:[\w.-]+\s+){0,2}(?:RFC|standard|specification|PEP)\b"
    r"|\b(?:RFC|PEP)\s*[- ]?\d+\s+(?:requires|mandates|specifies|требует|предписывает)"
    r"|\b(?:согласно|соответству[ею]\w*|по требованиям|как требует|в соответствии с)\s+"
    r"(?:[\w.-]+\s+){0,2}(?:спецификаци[иея]\w*|стандарт(?:у|а|ом|е)?\b|RFC|PEP)",
    re.I,
)
_MANAGER = re.compile(
    r"\b(?:push(?:es|ed|ing)?|enter(?:s|ed|ing)?|(?:async )?with(?=\s+\w+\s*[:,\x60])|"
    r"вход\w*|входит|открыва\w*|активиру\w*)\b",
    re.I,
)
_YIELD = re.compile(r"\byield(?:s|ed|ing)?\b", re.I)
_BEFORE = re.compile(r"\b(?:before|prior to|then|перед|до|затем|потом)\b", re.I)
_AFTER = re.compile(r"\b(?:after|после)\b", re.I)
_NEGATED = re.compile(r"\b(?:not|no|never|не|нет|без)\b", re.I)
_OLD = re.compile(
    r"\b(?:base (?:version|revision)|old version|previously|исходн\w+ верси\w+|раньше)\b", re.I
)
_NEW = re.compile(
    r"\b(?:target (?:version|revision)|new version|целев\w+ верси\w+|новой версии)\b", re.I
)


def _declared_order(text: str) -> bool | None:
    """Return whether the text explicitly says it enters a context before yielding."""
    for phrase in re.split(r"[.;!?]", text):
        manager = _MANAGER.search(phrase)
        suspended = _YIELD.search(phrase)
        if not manager or not suspended or _NEGATED.search(phrase):
            continue
        i, j = sorted((manager.start(), suspended.start()))
        between = phrase[i:j]
        before, after = bool(_BEFORE.search(between)), bool(_AFTER.search(between))
        if before != after:
            return (manager.start() < suspended.start()) == before
    return None


def _manager_order(book: EvidenceBook, rows: list[Data], text: str) -> bool | None:
    """Compare only unambiguous statements in one lexical scope and revision."""
    spans: dict[tuple[str, str], list[tuple[int, int]]] = defaultdict(list)
    for row in rows:
        spans[row["side"], row["path"]].append((row["start_line"], row["end_line"]))
    sentinel = bool(
        re.search(r"\bsentinel\b|\byield(?:s|ed|ing)?\s+[\x60'\"]?None\b|сигнальн\w*", text, re.I)
    )
    pairs = []
    for (side, path), sections in spans.items():
        corpus = book.target if side == "target" else book.base
        if corpus is None:
            continue
        for symbol in corpus.by_path[path]:
            entries, yields = [], []
            for item in symbol.meta.get("actions", ()):
                if not any(a <= item["line"] <= item["end"] <= b for a, b in sections):
                    continue
                if item["kind"] == "with":
                    entries.append(item)
                if item["kind"] == "yield" and (not sentinel or item["text"] == "yield None"):
                    yields.append(item)
            if len(entries) != 1 or len(yields) != 1:
                if entries and yields:
                    return None
                continue
            entry, pause = entries[0], yields[0]
            if entry["guards"] != pause["guards"] or entry["line"] == pause["line"]:
                return None
            pairs.append(entry["line"] < pause["line"])
    return pairs[0] if len(pairs) == 1 else None


def consistent(text: str, ids: list[str], book: EvidenceBook) -> bool:
    """Reject explicit inventions or reversed ordering. Passing is not semantic proof."""
    rows = [book.records[eid] for eid in ids]
    for path in _PATH.findall(text):
        if not any(row["path"] == path or row["path"].endswith("/" + path) for row in rows):
            return False
    for start, end in _LINE.findall(text):
        if not any(
            row["start_line"] <= int(start) <= int(end or start) <= row["end_line"] for row in rows
        ):
            return False
    for name in set(_TEST.findall(text)):
        if not any(name in row["text"] or name in row["path"] for row in rows):
            return False
    # A nearby link in a comment cannot establish a requirement imposed by an external standard.
    if _NORMATIVE.search(text) and all(row["path"].endswith((".py", ".pyi")) for row in rows):
        return False
    if (
        _IMPORT_BREAK.search(text)
        and not _NEGATED.search(text)
        and re.search(
            r"signature|parameter order|argument order|сигнатур|порядк\w* (?:параметр|аргумент)",
            text,
            re.I,
        )
    ):
        return False
    if book.base is not None:
        sides = {row["side"] for row in rows}
        if (_OLD.search(text) and "base" not in sides) or (
            _NEW.search(text) and "target" not in sides
        ):
            return False
        declared = _declared_order(text)
        if declared is not None and len(sides) == 1:
            actual = _manager_order(book, rows, text)
            if actual is not None and actual != declared:
                return False
    return True
