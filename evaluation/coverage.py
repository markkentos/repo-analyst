"""Coordinate coverage measures availability, never truth or semantic support."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from evaluation.cards import Card, Fact, Location
from evaluation.inventory import Bank
from repomind.errors import Problem
from repomind.search.corpus import Data


@dataclass(frozen=True)
class Span:
    repo: str
    sha: str
    path: str
    start: int
    end: int

    @classmethod
    def from_row(cls, row: Data) -> Span:
        return cls(row["repo"], row["sha"], row["path"], row["start"], row["end"])

    @classmethod
    def of(cls, card: Card, loc: Location) -> Span:
        return cls(card.repo, loc.sha or card.sha, loc.path, loc.start, loc.end)


def hit(required: Span, shown: Iterable[Span]) -> bool:
    """Merge overlapping and adjacent intervals, with inclusive, one-based endpoints."""
    missing = required.start
    pairs = sorted(
        (r.start, r.end)
        for r in shown
        if (r.repo, r.sha, r.path) == (required.repo, required.sha, required.path)
        and r.start >= 1
        and r.end >= r.start
    )
    for lo, hi in pairs:
        if lo > missing:
            break
        missing = max(missing, hi + 1)
        if missing > required.end:
            return True
    return False


def covered(card: Card, fact: Fact, shown: list[Span]) -> bool:
    return any(all(hit(Span.of(card, loc), shown) for loc in group) for group in fact.any_of)


def coverage(card: Card, rows: Iterable[Data], *, top: int | None = None) -> float | None:
    if not card.facts:
        return None
    seen: set[Span] = set()
    shown: list[Span] = []
    for row in rows:
        span = Span.from_row(row)
        if span in seen:
            continue
        if top is not None and len(seen) >= top:
            break
        seen.add(span)
        if not row.get("clipped"):
            shown.append(span)
    return sum(covered(card, fact, shown) for fact in card.facts) / len(card.facts)


def references(repo: str, rows: list[Data]) -> list[Data]:
    return [
        {
            "repo": repo,
            "sha": row["sha"],
            "path": row["path"],
            "start": row.get("start", row.get("start_line")),
            "end": row.get("end", row.get("end_line")),
            **({"clipped": True} if row.get("clipped") else {}),
        }
        for row in rows
    ]


def inspect_answer(bank: Bank, card: Card, answer: Data) -> list[str]:
    """Independently reopen every cited location and check links, sides and graph IDs."""
    faults: list[str] = []
    known: set[str] = set()
    for i, link in enumerate(answer.get("evidence", ())):
        try:
            sha = link["sha"]
            source = bank.items.get((card.repo, sha))
            if source is None or link["id"] in known:
                raise ValueError
            if (link["side"] == "target" and sha != card.sha) or (
                link["side"] == "base" and sha != card.base_sha
            ):
                raise ValueError
            if link["side"] not in {"base", "target"}:
                raise ValueError
            original = source.read(link["path"], link["start_line"], link["end_line"])
            if link["url"] != original["url"] or link["snapshot_id"] != source.id:
                raise ValueError
            known.add(link["id"])
        except (Problem, KeyError, ValueError, TypeError):
            faults.append(f"evidence-{i}")
    graph = answer.get("graph") or {}
    for key, rows in [
        ("claim", answer.get("claims", [])),
        *((k, graph.get(k, [])) for k in ("nodes", "edges", "unresolved")),
    ]:
        for j, row in enumerate(rows):
            ids = row.get("evidence_ids")
            if not ids or not all(eid in known for eid in ids):
                faults.append(f"{key}-{j}")
    return faults


def pairs(answer: Data) -> set[tuple[int, str]]:
    return {
        (i, key) for i, row in enumerate(answer.get("claims", [])) for key in row["evidence_ids"]
    }
