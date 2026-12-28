"""Compare complete, rated tuning trials without overwriting prior failures."""

from __future__ import annotations

import argparse
from pathlib import Path

from evaluation.cards import Card, load_cards
from evaluation.inventory import write_json
from evaluation.review import apply_ratings, load_run
from repomind.search.corpus import Data


def changes(previous: Data, current: Data) -> list[str]:
    reasons = []
    if current["broken"] and set(current["broken"]) - set(previous["broken"]):
        reasons.append("broken_reference")
    if "version" in current["reasons"] and "version" not in previous["reasons"]:
        reasons.append("version")
    if previous["success"] and not current["success"]:
        reasons.append("lost_answer")
    return reasons


def stage(previous: Data, current: Data) -> str:
    if current["status"] != "success":
        return str(current["error"] or current["status"])
    if current["broken"]:
        return "verification"
    if current["coverage"] is not None and current["coverage"] < 1:
        if current["recall_at_5"] < previous["recall_at_5"]:
            return "retrieval"
        return "context"
    return "generation" if current["usage"]["generations"] else "routing"


def compare(previous: list[Data], current: list[Data], cards: list[Card]) -> list[Data]:
    def indexed(rows: list[Data]) -> dict[tuple[str, str, int], Data]:
        result = {(x["variant"], x["id"], x["repeat"]): x for x in rows}
        if len(result) != len(rows):
            raise ValueError("Duplicated attempts")
        return result

    before, after = indexed(previous), indexed(current)
    if before.keys() != after.keys():
        raise ValueError("Mismatched experiment arms")
    questions = {q.id: q for q in cards}
    result = []
    for key in sorted(before):
        left, right = before[key], after[key]
        if not (issues := changes(left, right)):
            continue
        card = questions[key[1]]
        result.append(
            {
                "variant": key[0],
                "id": key[1],
                "repeat": key[2],
                "question": card.question,
                "repo": card.repo,
                "base": card.base_sha,
                "sha": card.sha,
                "issues": issues,
                "first_suspected_stage": stage(left, right),
                "previous": details(left),
                "current": details(right),
            }
        )
    return result


def details(row: Data) -> Data:
    return {
        k: row[k]
        for k in (
            "rating",
            "sequence",
            "status",
            "error",
            "success",
            "reasons",
            "broken",
            "recall_at_5",
            "coverage",
            "cited_facts",
            "context",
        )
    }


def read(root: Path, cards: list[Card]) -> tuple[str, list[Data]]:
    manifest, attempts = load_run(root, cards)
    if manifest["held_out"] or manifest["phase"] != "model":
        raise ValueError("Compare only model runs on the tuning set")
    return manifest["product"], apply_ratings(attempts, cards, root)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("previous", type=Path)
    parser.add_argument("current", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    cards = load_cards()
    before, previous = read(args.previous, cards)
    after, current = read(args.current, cards)
    write_json(
        args.out,
        {
            "previous": before,
            "current": after,
            "regressions": compare(previous, current, cards),
        },
    )


if __name__ == "__main__":
    main()
