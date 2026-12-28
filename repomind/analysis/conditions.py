"""Render the polarity of static conditions consistently across traces and prompts."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any


def guard_label(mark: dict[str, Any]) -> str:
    text = str(mark.get("text", "")).strip()
    kind = str(mark["kind"])
    if kind == "if":
        return text
    if kind == "else":
        return f"not ({text})"
    if kind == "for":
        return f"for … in {text}"
    return f"{kind} {text}".strip()


def guard_labels(marks: Iterable[dict[str, Any]]) -> list[str]:
    conditions = []
    for mark in marks:
        if mark.get("outer_omitted"):
            conditions.append("…")
        conditions.append(guard_label(mark))
    return conditions
