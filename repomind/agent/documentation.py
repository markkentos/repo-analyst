"""Cross-check explicit documented literals against a single implementation.

A sample invocation, an assertion about a different version or a conditional
return is not a statement of the current function's default or return value.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

from repomind.analysis.parser import Symbol
from repomind.search.corpus import Corpus
from repomind.search.retrieval import Search

if TYPE_CHECKING:
    from repomind.agent.findings import Findings

_LITERAL = r"""(?:True|False|None|-?\d{1,15}(?:\.\d{1,12})?|"[^"\\\n]{0,64}"|'[^'\\\n]{0,64}')"""
_DEFAULT = re.compile(
    r"\b(?:defaults? to|default(?: value)?(?: is)?|по умолчанию(?: рав\w*| используется)?)"
    rf"\s*(?:[:=—]\s*|-\s+)?(?P<value>{_LITERAL})\s*[.)]?\s*$",
    re.I,
)
_RETURN = re.compile(rf"\b(?:returns?|возвращает)\s+(?P<value>{_LITERAL})\s*\.?\s*$", re.I)
_QUALIFIED = re.compile(
    r"\b(?:if|unless|when|except|example|previously|used to|older?|version|formerly|prior|"
    r"если|при|когда|пример\w*|раньше|услови\w*|верси\w*|до обновления)\b|>>>",
    re.I,
)
_DOC_QUESTION = re.compile(
    r"\b(?:readme|docs?|docstrings?|documentation|документаци\w*|докстринг\w*)\b", re.I
)


@dataclass(frozen=True)
class Literal:
    parameter: str | None
    value: str
    start: int
    end: int


def _implementation(c: Corpus, node: Symbol) -> list[Literal]:
    items = []
    header = c.definition(node)
    if node.meta.get("header_end", 0) <= header["end_line"]:
        for param in node.meta.get("parameters", []):
            value = param.get("default")
            if value and re.fullmatch(_LITERAL, value):
                items.append(Literal(param["name"], value, node.start_line, header["end_line"]))
    actions = node.meta.get("actions", ())
    returns = [item for item in actions if item["kind"] == "return"]
    if (
        len(returns) == 1
        and not returns[0]["guards"]
        and not node.meta.get("actions_truncated")
        and not any(op["kind"] == "yield" for op in actions)
    ):
        op = returns[0]
        if match := re.fullmatch(rf"return ({_LITERAL})", op["text"]):
            items.append(Literal(None, match[1], op["line"], op["end"]))
    return items


def _lines(c: Corpus, node: Symbol, search: Search) -> Iterator[tuple[str, int, str]]:
    blocks = node.meta.get("blocks", [])
    if node.doc and len(blocks) > 1:
        first = blocks[0]
        last = min(first + 119, blocks[1] - 1)
        if last >= first:
            for n, raw in enumerate(c.read(node.path, first, last)["text"].split("\n"), first):
                value = raw.strip().removeprefix('"""').removesuffix('"""')
                value = value.removeprefix("'''").removesuffix("'''").strip()
                if value and value in node.doc:
                    yield node.path, n, value
    names = {
        item.qualname
        for item in c.by_name[node.name]
        if item.kind in {"function", "method"} and c.file(item.path).role == "implementation"
    }
    # Requiring a qualified reference for homonyms avoids joining two unrelated APIs.
    subject = node.name if len(names) == 1 else node.qualname
    mention = re.compile(rf"(?<![\w.]){re.escape(subject)}(?!\w)")
    visited = set()
    for fragment in search.fragments[:20]:
        if fragment.role != "documentation" or fragment.clipped:
            continue
        for n, line in enumerate(fragment.body.split("\n"), fragment.start_line):
            key = (fragment.path, n)
            if key not in visited and len(line) <= 512 and mention.search(line):
                visited.add(key)
                yield fragment.path, n, line


def _read_value(line: str, expected: Literal, node: Symbol) -> str | None:
    if len(line) > 512 or _QUALIFIED.search(line):
        return None
    prose = line.replace("`", "").strip()
    match = (_DEFAULT if expected.parameter else _RETURN).search(prose)
    if not match:
        return None
    if expected.parameter:
        before = prose[: match.start()]
        mentioned = [
            p["name"]
            for p in node.meta.get("parameters", [])
            if p["name"] not in {"self", "cls"}
            and re.search(rf"\b{re.escape(p['name'])}\b", before)
        ]
        if mentioned != [expected.parameter]:
            return None
    return match["value"]


def _equivalent(left: str, right: str) -> bool:
    if left.startswith(("'", '"')) and right.startswith(("'", '"')):
        return left[1:-1] == right[1:-1]
    return left.casefold() == right.casefold()


def cross_check(f: Findings, node: Symbol, search: Search) -> None:
    if node.kind not in {"method", "function"} or f.c.file(node.path).role != "implementation":
        return
    literals = _implementation(f.c, node)
    if not literals:
        return
    interested = _DOC_QUESTION.search(f.intent.question)
    shown = 0
    for path, number, line in _lines(f.c, node, search):
        for item in literals:
            declared = _read_value(line, item, node)
            if not declared:
                continue
            conflict = not _equivalent(declared, item.value)
            if not conflict and not interested:
                continue
            doc = f.book.add(f.c, path, number, number, purpose="documentation")
            actual = f.book.add(f.c, node.path, item.start, item.end, purpose="implementation")
            if not doc or not actual:
                continue
            if item.parameter:
                label = f.say(
                    f"Значение {item.parameter} по умолчанию", f"Default for {item.parameter}"
                )
                location = f.say("в сигнатуре", "in the signature")
            else:
                label = f.say("Возвращаемое значение", "Return value")
                location = f.say("в выражении return", "in the return statement")
            source = f.say("строка документации", "docstring") if path == node.path else path
            note = f.say(
                f"{label} для {node.qualname}. Источник «{source}» указывает {declared}, {location} — {item.value}.",
                f"{label} in {node.qualname}. The {source} specifies {declared}. The value {location} is {item.value}.",
            )
            group = (
                f.say("Расхождение", "Discrepancy")
                if conflict
                else f.say("Документация", "Documentation")
            )
            f.add(note, [doc, actual], group=group, priority=9 if conflict else 3)
            if conflict:
                f.contrasts[note] = (declared, item.value)
            f.hint(group + " | " + note, [doc, actual])
            shown += 1
            if shown == 2:
                return
