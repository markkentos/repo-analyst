"""Prepare an anonymized score sheet. A reviewer supplies semantic judgements."""

from __future__ import annotations

import argparse
import gzip
import json
import secrets
from collections import Counter
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter

from evaluation.cards import ROOT, Card, Strict, load_cards
from evaluation.coverage import Span, coverage, covered, pairs, references
from evaluation.inventory import write_json
from evaluation.run import ordering
from repomind.runner.profiles import canonical, checksum
from repomind.search.corpus import Data

type Reason = Literal[
    "retrieval",
    "context",
    "wrong_symbol",
    "generation",
    "omission",
    "scenario",
    "citation",
    "version",
    "refusal",
    "unsupported",
    "technical",
    "budget",
    "ambiguous",
]
type Number = Annotated[int, Field(ge=0, strict=True)]


class Judgement(Strict):
    label: str = Field(pattern=r"^[a-f0-9]{16}$")
    # Each entry lists the zero-based claim numbers that state the corresponding fact.
    facts: list[list[Number]]
    supported: list[tuple[Number, str]]
    scenario_ok: bool = Field(strict=True)
    hallucination: bool = Field(strict=True)
    refusal_ok: bool | None = Field(strict=True)
    reasons: list[Reason]
    note: str = Field(min_length=1, max_length=1500)


def load_run(root: Path, cards: list[Card]) -> tuple[Data, list[Data]]:
    manifest = json.loads((root / "run.json").read_bytes())
    dataset = checksum(canonical([c.model_dump(mode="json") for c in cards]))
    if dataset != manifest["data"]:
        raise ValueError("Reference set changed since the run")
    order = ordering(cards, manifest["plan"], manifest["seed"])
    journal = root / "attempts.jsonl"
    if journal.exists():
        with journal.open("rb") as stream:
            rows = [json.loads(line) for line in stream]
    else:
        with gzip.open(root / "attempts.jsonl.gz", "rb") as archive:
            rows = [json.loads(line) for line in archive]
    if len(rows) != manifest["attempts"] or len(rows) != len(order):
        raise ValueError("Incomplete block. Retain the journal and rerun the entire block.")
    for i, ((q, variant, repeat), row) in enumerate(zip(order, rows, strict=True)):
        if (
            row["sequence"] != i + 1
            or [row["id"], row["variant"], row["repeat"]] != manifest["order"][i]
            or (row["id"], row["variant"], row["repeat"]) != (q.id, variant, repeat)
            or (row["repo"], row["sha"], row["base_sha"]) != (q.repo, q.sha, q.base_sha)
            or row["status"] not in {"success", "failed", "limited"}
            or row["recall_at_5"] != coverage(q, row["first"], top=5)
            or (manifest["phase"] != "search" and row["coverage"] != coverage(q, row["context"]))
        ):
            raise ValueError(f"Attempt {i + 1} does not match the manifest or its recorded context")
    return manifest, rows


def blind(rows: list[Data], cards: list[Card], destination: Path) -> None:
    by_id = {q.id: q for q in cards}
    keys = {}
    packets = []
    for row in rows:
        label = secrets.token_hex(8)
        answer = row["answer"]
        keys[label] = checksum(canonical(row))
        packets.append(
            {
                "label": label,
                "task": by_id[row["id"]].model_dump(mode="json", exclude_none=True),
                "status": row["status"],
                "result": answer.get("status"),
                "claims": [
                    {k: claim[k] for k in ("kind", "text", "evidence_ids")}
                    for claim in answer.get("claims", [])
                ],
                "evidence": [
                    {k: v for k, v in item.items() if k != "snapshot_id"}
                    for item in answer.get("evidence", [])
                ],
                "limitations": answer.get("limitations", []),
                "follow_up": answer.get("follow_up"),
                "choices": answer.get("choices", []),
                "graph": answer.get("graph"),
            }
        )
    secrets.SystemRandom().shuffle(packets)
    destination.mkdir(parents=True, exist_ok=False)
    write_json(destination / "private-keys.json", keys)
    write_json(destination / "questions.json", packets)
    write_json(
        destination / "ratings.json",
        [
            {
                "label": p["label"],
                "facts": [[] for _ in p["task"]["facts"]],
                "supported": [],
                "scenario_ok": None,
                "hallucination": None,
                "refusal_ok": None,
                "reasons": [],
                "note": "",
            }
            for p in packets
        ],
    )


def grade(card: Card, row: Data, rating: Judgement) -> Data:
    answer = row["answer"]
    claims = answer.get("claims", [])
    available = pairs(answer)
    supported = set(rating.supported)
    if (
        len(rating.facts) != len(card.facts)
        or any(i >= len(claims) for group in rating.facts for i in group)
        or any(len(indices) != len(set(indices)) for indices in rating.facts)
        or len(supported) != len(rating.supported)
        or not supported <= available
        or (rating.refusal_ok is None) != card.answerable
    ):
        raise ValueError(f"Inconsistent grading for {rating.label}")
    links = {
        item["id"]: Span.from_row(references(card.repo, [item])[0])
        for item in answer.get("evidence", [])
        if item.get("side") in {"base", "target"}
    }
    ok = row["status"] == "success"
    declined = answer.get("status") in {"insufficient_evidence", "needs_clarification"}
    verified = [
        covered(card, fact, [links[eid] for i, eid in supported if i in indices and eid in links])
        for fact, indices in zip(card.facts, rating.facts, strict=True)
    ]
    principal = ok and not row["broken"] and not rating.hallucination and rating.scenario_ok
    if card.answerable:
        passed = (
            principal
            and all(verified)
            and not declined
            and answer.get("status") in {"answered", "partial"}
        )
    else:
        passed = principal and declined and rating.refusal_ok is True
    if not passed and not rating.reasons:
        raise ValueError(f"Give at least one failure reason for {rating.label}")
    return {
        "rating": rating.label,
        "success": int(passed),
        "solved": int(passed) if card.answerable else None,
        "cited_facts": verified,
        "citation_coverage": sum(verified) / len(verified) if verified else None,
        "semantic_pairs": len(supported),
        "pairs": len(available),
        "extra_refusal": int(ok and declined) if card.answerable else None,
        "correct_refusal": int(passed) if not card.answerable else None,
        "reasons": list(dict.fromkeys(rating.reasons)),
    }


def apply_ratings(rows: list[Data], cards: list[Card], folder: Path) -> list[Data]:
    keys: dict[str, str] = json.loads((folder / "private-keys.json").read_bytes())
    grades = TypeAdapter(list[Judgement]).validate_json((folder / "ratings.json").read_bytes())
    if Counter(keys.values()) != Counter(checksum(canonical(r)) for r in rows) or (
        Counter(g.label for g in grades) != Counter(keys.keys())
    ):
        raise ValueError("Missing, duplicated or changed attempts or ratings")
    by_id = {q.id: q for q in cards}
    lookup = {keys[g.label]: g for g in grades}
    return [{**r, **grade(by_id[r["id"]], r, lookup[checksum(canonical(r))])} for r in rows]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--cards", type=Path, default=ROOT / "tuning.json")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    cards = load_cards(args.cards)
    manifest, rows = load_run(args.run, cards)
    if manifest["phase"] == "search":
        parser.error("Search-only records have no answer to score")
    blind(rows, cards, args.out)


if __name__ == "__main__":
    main()
