"""Conservative bounds for the literal data sent to a byte-level language model."""

from __future__ import annotations

import json

from repomind.search.corpus import Data


def _encoded(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def source_cost(text: str) -> int:
    # Each byte of the JSON string contents can take a token. The surrounding
    # quotation marks are framing, accounted for in the provider request.
    return _encoded(text) - 2


def conversation_context(history: list[Data], summary: str, limit: int) -> tuple[list[Data], str]:
    """Retain four recent pairs when possible. Never truncate a selected identifier."""
    pairs = history[-4:]
    summary = summary[-400:]

    def fit(width: int) -> tuple[list[Data], str] | None:
        kept = []
        for pair in pairs:
            row = {key: pair.get(key) for key in ("mode", "symbol")}
            for key in ("question", "summary"):
                value = str(pair.get(key) or "")
                row[key] = value if len(value) <= width else value[:width] + "…"
            kept.append(row)
        prior = summary[-width:] if width else ""
        data: Data = {}
        if kept:
            data["history"] = kept
        if prior:
            data["earlier_selections"] = prior
        return (kept, prior) if _encoded(data) <= limit else None

    if full := fit(560):
        return full
    # For small configured budgets prefer a recent pair over several unreadable stubs.
    while pairs and not fit(24):
        if len(pairs) == 1 and summary:
            summary = ""
        else:
            pairs = pairs[1:]
    lower, upper = 0, 560
    while lower < upper:
        middle = (lower + upper + 1) // 2
        if fit(middle) is None:
            upper = middle - 1
        else:
            lower = middle
    return fit(lower) or ([], "")
