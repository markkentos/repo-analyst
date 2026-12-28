"""Conservative checks for contradictions we can detect in the cited ranges."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import TYPE_CHECKING

from repomind.agent.cases import cases, combines_expectations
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
_SIGNATURE = re.compile(
    r"signature|parameter order|argument order|сигнатур|порядк\w* (?:параметр|аргумент)", re.I
)
_INEVITABLE = re.compile(
    r"\b(?:will|would|must|necessarily)\s+(?:also\s+)?(?:fail|break|require|need|be updated)\b"
    r"|\b(?:сломает\w*|упад[её]т|упадут|прид[её]тся|потребу(?:ет|ются)|перестан\w* работать)\b",
    re.I,
)
_UNSPECIFIED = re.compile(
    r"\bany (?:change to (?:the )?|change in (?:the )?)?signature\b"
    r"|\bif (?:the |its )?signature (?:changes|is changed)\b"
    r"|\bлюб\w+ (?:смен\w*|изменени\w*) сигнатур\w*"
    r"|\bесли (?:изменить сигнатуру|сигнатура изменится)\b",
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
_IN_SCOPE = re.compile(
    r"\b(?:inside|within|in|внутри|в)\s+(?:(?:the\s+)?(?:method|function|методе|функции)\s+)?"
    r"['\x60«\"]*((?:[^\W\d]\w*\.)+[^\W\d]\w*)",
    re.I,
)
_INSTANT = re.compile(
    r"\b(?:immediately\s+returns?|returns?\b.{0,30}\bimmediately|"
    r"(?:function|request|pipeline)\s+(?:terminates|stops|is aborted)|"
    r"(?:выполнение|функция|запрос|обработка)\s+(?:завершается|прерывается)|"
    r"(?:сразу|немедленно)\s+возвраща\w+|возвраща\w+\b.{0,25}\b(?:сразу|немедленно))\b",
    re.I,
)
_NO_DEFAULT = re.compile(
    r"\b(?:without (?:a )?default(?: value)?|no default(?: value)?|без (?:значения )?по умолчанию)"
    r"\s*[(\x60—:-]+\s*[\x60 ]*default\s+(?:is\s+not|!=)\s*None\b",
    re.I,
)


def _owner_matches(text: str, rows: list[Data], book: EvidenceBook) -> bool:
    """A claim about code *inside* a named method needs lines belonging to that method."""
    for location in _IN_SCOPE.finditer(text):
        symbol = location[1]
        if symbol.startswith(("self.", "cls.")) or symbol.endswith((".py", ".pyi")):
            continue
        known = False
        for row in rows:
            corpus = book.target if row["side"] == "target" else book.base
            if not corpus:
                continue
            candidates = [
                node for node in corpus.resolve(symbol) if node.kind in {"function", "method"}
            ]
            known |= bool(candidates)
            if any(
                node.path == row["path"]
                and row["start_line"] <= node.end_line
                and node.start_line <= row["end_line"]
                for node in candidates
            ):
                break
        else:
            if known:
                return False
    return True


def _deferred_exit(text: str, rows: list[Data], book: EvidenceBook) -> bool:
    """Recognize a result routed through one finalizer, rather than a direct early return."""
    if not _INSTANT.search(text) or re.search(
        r"\b(?:does not|doesn.t|not immediately|не сразу|не возвраща\w*)\b", text, re.I
    ):
        return False
    for row in rows:
        corpus = book.target if row["side"] == "target" else book.base
        if not corpus:
            continue
        for symbol in corpus.by_path[row["path"]]:
            if symbol.meta.get("actions_truncated"):
                continue
            actions = symbol.meta.get("actions", ())
            exits = [item for item in actions if item["kind"] == "return"]
            if len(exits) != 1 or exits[0]["guards"]:
                continue
            end = exits[0]
            if not row["start_line"] <= end["line"] <= end["end"] <= row["end_line"]:
                continue
            dispatch = re.fullmatch(r"return (?:await )?([\w.]+)\((\w+)(?:, .+)?\)", end["text"])
            if not dispatch or dispatch[1].split(".")[-1] in text:
                continue
            for item in actions:
                if not row["start_line"] <= item["line"] < end["line"]:
                    continue
                assign = re.match(
                    rf"{re.escape(dispatch[2])}(?:: [^=]+)? = (?:await )?([\w.]+)\(", item["text"]
                )
                if assign and re.search(rf"\b{re.escape(assign[1].split('.')[-1])}\b", text):
                    return True
    return False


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


def manager_order(book: EvidenceBook, rows: list[Data], text: str) -> bool | None:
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
    if _NO_DEFAULT.search(text) and not re.search(
        r"\b(?:false|лож\w+|не выполня\w+|не срабатыва\w+)\b", text, re.I
    ):
        return False
    if not _owner_matches(text, rows, book) or _deferred_exit(text, rows, book):
        return False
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
        for row in rows:
            corpus = book.target if row["side"] == "target" else book.base
            if not corpus:
                continue
            for test in corpus.by_name.get(name, ()):
                if test.path == row["path"] and combines_expectations(
                    text, cases(test, row["start_line"], row["end_line"])
                ):
                    return False
    # A nearby link in a comment cannot establish a requirement imposed by an external standard.
    if _NORMATIVE.search(text) and all(row["path"].endswith((".py", ".pyi")) for row in rows):
        return False
    # A compatible extension can leave every existing caller intact.
    if (
        _SIGNATURE.search(text)
        and not _NEGATED.search(text)
        and (_IMPORT_BREAK.search(text) or (_UNSPECIFIED.search(text) and _INEVITABLE.search(text)))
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
            actual = manager_order(book, rows, text)
            if actual is not None and actual != declared:
                return False
    return True
