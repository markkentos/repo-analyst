"""Split on source boundaries. Synthetic headers never become evidence."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from repomind.analysis.parser import Parsed, Symbol, stable_id
from repomind.ingest.content import Document, lines
from repomind.search.lexicon import lexemes, tokens

Count = Callable[[str], int]
MAX_TOKENS = 800
TARGET = 480
OVERLAP = 80


@dataclass(slots=True)
class Fragment:
    id: str
    path: str
    node_id: str | None
    symbol: str
    kind: str
    role: str
    start_line: int
    end_line: int
    header: str
    body: str
    token_count: int
    input_hash: str
    lexical: str
    clipped: bool

    @property
    def model_input(self) -> str:
        return self.header + self.body


def _fit(text: str, available: int, count: Count) -> str:
    if count(text) <= available:
        return text
    left, right = 0, len(text)
    while left + 1 < right:
        mid = (left + right) // 2
        if count(text[:mid]) <= available:
            left = mid
        else:
            right = mid
    return text[:left]


def _segments(unit: Parsed, total: int) -> Iterator[tuple[int, int, Symbol, list[str]]]:
    children: dict[str, list[Symbol]] = defaultdict(list)
    for symbol in unit.symbols:
        if symbol.parent_id and symbol.kind in {"function", "method", "class"}:
            children[symbol.parent_id].append(symbol)

    def visit(node: Symbol, lo: int, hi: int) -> Iterator[tuple[int, int, Symbol, list[str]]]:
        start = lo
        methods = [s.name for s in children[node.id] if s.kind == "method"]
        for child in children[node.id]:
            if start < child.start_line:
                yield start, child.start_line - 1, node, methods
            yield from visit(child, child.start_line, child.end_line)
            start = child.end_line + 1
        if start <= hi:
            yield start, hi, node, methods

    yield from visit(unit.symbols[1], 1, total)


def _headings(rows: list[str]) -> Iterator[tuple[int, int, str]]:
    stack: list[tuple[int, str]] = []
    levels: dict[str, int] = {}
    start = 1
    for i, row in enumerate(rows):
        if not row.strip():
            continue
        match = re.match(r"^#{1,6}\s+(.+)", row)
        if match:
            depth = len(row) - len(row.lstrip("#"))
            title = match[1]
        elif i + 1 < len(rows) and re.fullmatch(r"([=#~^-])\1{2,}\s*", rows[i + 1]):
            marker = rows[i + 1][0]
            depth = levels.setdefault(marker, len(levels) + 1)
            title = row
        else:
            continue
        if i >= start:
            yield start, i, " / ".join(part for _, part in stack)
        stack = [(d, t) for d, t in stack if d < depth]
        stack.append((depth, title.strip()[:160]))
        start = i + 1
    if start <= len(rows):
        yield start, len(rows), " / ".join(part for _, part in stack)


def _windows(
    rows: list[str],
    lo: int,
    hi: int,
    header: str,
    blocks: set[int],
    count: Count,
) -> Iterator[tuple[int, int, str, bool]]:
    # Line numbers stay inclusive. Only a single overlong line requires a clipped search input.
    if count(header + "\n".join(rows[lo - 1 : hi])) <= MAX_TOKENS:
        yield lo, hi, "\n".join(rows[lo - 1 : hi]), False
        return
    costs = [count(row + "\n") for row in rows[lo - 1 : hi]]
    head_cost = count(header)
    start = lo
    while start <= hi:
        end = start - 1
        size = head_cost
        boundary = None
        while end < hi:
            next_size = size + costs[end + 1 - lo]
            if next_size > MAX_TOKENS - 4 or (end >= start and next_size > TARGET):
                break
            end += 1
            size = next_size
            if (end + 1 in blocks or not rows[end - 1].strip()) and size >= 150:
                boundary = end
        hard_cut = end < hi and boundary is None
        if boundary is not None and end < hi:
            end = boundary
        end = max(start, end)
        raw = "\n".join(rows[start - 1 : end])
        while count(header + raw) > MAX_TOKENS and end > start:
            end -= 1
            raw = "\n".join(rows[start - 1 : end])
        clipped = count(header + raw) > MAX_TOKENS
        if clipped:
            raw = _fit(raw, MAX_TOKENS - head_cost - 4, count)
        yield start, end, raw, clipped
        if end == hi:
            break
        nxt = end + 1
        if hard_cut:
            overlap = 0
            while nxt > start + 1 and overlap + costs[nxt - 1 - lo] <= OVERLAP:
                nxt -= 1
                overlap += costs[nxt - lo]
        start = nxt


def chunk(doc: Document, unit: Parsed | None, count: Count = tokens) -> list[Fragment]:
    rows = lines(doc.text)
    result: list[Fragment] = []

    def section(lo: int, hi: int, symbol: Symbol | None, label: str) -> None:
        kind = symbol.kind if symbol else doc.language
        name = symbol.qualname if symbol else label
        signature = symbol.signature if symbol else ""
        header = (
            f"[metadata {doc.role} {kind}] {doc.path} {name} {signature} {label if symbol else ''}"
        )
        header = _fit(header.strip(), 140, count) + "\n"
        blocks = set(symbol.meta.get("blocks", ())) if symbol else set()
        for start, end, body, clipped in _windows(rows, lo, hi, header, blocks, count):
            if not body.strip():
                continue
            model_input = header + body
            token_count = count(model_input)
            if token_count > MAX_TOKENS:
                raise ValueError("Chunk larger than encoder input limit")
            result.append(
                Fragment(
                    stable_id(doc.path, start, end, symbol.id if symbol else ""),
                    doc.path,
                    symbol.id if symbol else None,
                    name,
                    kind,
                    doc.role,
                    start,
                    end,
                    header,
                    body,
                    token_count,
                    hashlib.sha256(model_input.encode()).hexdigest(),
                    " ".join(lexemes(model_input)),
                    clipped,
                )
            )

    if unit:
        for lo, hi, symbol, methods in _segments(unit, len(rows)):
            label = "interface: " + ", ".join(methods[:30]) if methods else ""
            section(lo, hi, symbol, label)
    elif doc.language in {"markdown", "rst", "text"}:
        for lo, hi, title in _headings(rows):
            section(lo, hi, None, title)
    else:
        section(1, len(rows), None, "")
    return result
