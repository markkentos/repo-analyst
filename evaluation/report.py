"""Compute project-balanced evaluation statistics. Unmeasured gates remain open."""

from __future__ import annotations

import argparse
import math
import random
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean, median
from typing import Any

from evaluation.cards import ROOT, load_cards
from evaluation.inventory import write_json
from evaluation.review import apply_ratings, load_run
from evaluation.run import SEED
from repomind.search.corpus import Data


def groups(rows: list[Data], key: str) -> dict[str, list[Data]]:
    result: dict[str, list[Data]] = defaultdict(list)
    for row in rows:
        result[row[key]].append(row)
    return dict(sorted(result.items()))


def weighted(rows: list[Data], metric: str) -> float | None:
    """Average repeats within a question, questions in a project, then projects equally."""
    eligible = [r for r in rows if r.get(metric) is not None]
    if not eligible:
        return None
    return float(
        mean(
            mean(mean(r[metric] for r in question) for question in groups(project, "id").values())
            for project in groups(eligible, "repo").values()
        )
    )


def distribution(values: list[float]) -> Data:
    if not values:
        return {"n": 0, "median": None, "p95": None}
    ordered = sorted(values)
    return {
        "n": len(values),
        "median": median(ordered),
        "p95": ordered[math.ceil(0.95 * len(values)) - 1],
        "total": sum(ordered),
    }


def summary(rows: list[Data]) -> Data:
    reviewed = all("rating" in r for r in rows)
    repeated = [r for r in rows if sum(t["name"] == "search_code" for t in r["tools"]) > 1]
    generative = [r for r in rows if r["usage"]["generations"] > 0]
    totals = {
        key: sum(r["usage"][key] for r in rows)
        for key in ("generations", "input_tokens", "cached_tokens", "output_tokens", "microdollars")
    }
    usd = totals["microdollars"] / 1_000_000
    successes = sum(r.get("success", 0) for r in rows)
    pairs = sum(r.get("pairs", 0) for r in rows)
    supported = sum(r.get("semantic_pairs", 0) for r in rows)
    timed = [r["duration_ms"] for r in rows]
    recall = weighted(rows, "recall_at_5")
    final = weighted(rows, "coverage")
    return {
        "questions": len(groups(rows, "id")),
        "attempts": len(rows),
        "projects": len(groups(rows, "repo")),
        "answerable_attempts": sum(r["recall_at_5"] is not None for r in rows),
        "generative_attempts": len(generative),
        "status": dict(Counter(r["status"] for r in rows)),
        "errors": dict(Counter(r["error"] for r in rows if r["error"])),
        "issues": dict(Counter(reason for r in rows for reason in r.get("reasons", []))),
        "recall_at_5": recall,
        "context": final,
        "context_gain": final - recall if final is not None and recall is not None else None,
        "solved": weighted(rows, "solved"),
        "solved_count": sum(r["solved"] or 0 for r in rows) if reviewed else None,
        "extra_refusal": weighted(rows, "extra_refusal"),
        "correct_refusal": weighted(rows, "correct_refusal"),
        "citation_coverage": weighted(rows, "citation_coverage"),
        "citation_precision": supported / pairs if reviewed and pairs else None,
        "pairs": pairs if reviewed else None,
        "supported": supported if reviewed else None,
        "broken": sum(len(r["broken"]) for r in rows),
        "success_count": successes if reviewed else None,
        "after_repeat_search": {
            "attempts": len(repeated),
            "solved": weighted(repeated, "solved"),
            "success": weighted(repeated, "success"),
        },
        "tools": distribution([len(r["tools"]) for r in rows]),
        "latency_ms": distribution(timed),
        "model_request_ms": distribution([r["duration_ms"] for r in generative]),
        "totals": totals,
        "missing_token_reports": sum(
            r["usage"]["generations"]
            - sum(
                c.get("input") is not None and c.get("output") is not None
                for c in r["usage"]["calls"]
            )
            for r in rows
        ),
        "api_fee_usd": usd,
        "api_usd_per_success": usd / successes if reviewed and successes else None,
        "seconds_per_success": sum(timed) / 1000 / successes if reviewed and successes else None,
    }


def bootstrap(
    rows: list[Data], candidate: str, control: str, metric: str = "solved"
) -> Data | None:
    differences = {}
    for project, part in groups(rows, "repo").items():
        variants = groups(part, "variant")
        scores = []
        for version in (candidate, control):
            value = weighted(variants.get(version, []), metric)
            if value is None:
                return None
            scores.append(value)
        differences[project] = scores[0] - scores[1]
    if not differences:
        return None
    values = list(differences.values())
    rng = random.Random(SEED)
    samples = sorted(sum(rng.choices(values, k=len(values))) / len(values) for _ in range(10_000))

    def percentile(q: float) -> float:
        offset = q * (len(samples) - 1)
        n = int(offset)
        return samples[n] + (offset - n) * (samples[n + 1] - samples[n])

    return {
        "candidate": candidate,
        "control": control,
        "metric": metric,
        "projects": differences,
        "delta": mean(values),
        "low": percentile(0.025),
        "high": percentile(0.975),
        "seed": SEED,
        "samples": len(samples),
    }


GATES = {
    "context": (">=", 0.80),
    "citation_coverage": (">=", 0.80),
    "solved": (">=", 0.70),
    "extra_refusal": ("<=", 0.10),
    "correct_refusal": (">=", 5 / 6),
    "citation_precision": (">=", 0.95),
    "broken": ("<=", 0.0),
}


def acceptance(overall: Data, manifest: Data) -> Data:
    gates = {}
    for key, (direction, target) in GATES.items():
        value = overall[key]
        gates[key] = {
            "observed": value,
            "operator": direction,
            "target": target,
            "passed": None
            if value is None
            else value >= target
            if direction == ">="
            else value <= target,
        }
    eligible = (
        manifest["held_out"]
        and not manifest["dirty"]
        and manifest["phase"] == "model"
        and overall["projects"] == 6
        and overall["questions"] == 60
        and overall["answerable_attempts"] == 48
        and overall["attempts"] == 60
    )
    return {
        "eligible_block": eligible,
        "criteria": gates,
        "thresholds_met": eligible and all(gate["passed"] is True for gate in gates.values()),
    }


def report(manifest: Data, rows: list[Data]) -> Data:
    variants = groups(rows, "variant")
    result: dict[str, Any] = {}
    for v, part in variants.items():
        result[v] = {
            "overall": summary(part),
            **{
                key: {k: summary(group) for k, group in groups(part, key).items()}
                for key in ("repo", "language", "scenario")
            },
        }
    return {
        "product": manifest["product"],
        "dataset": manifest["data"],
        "plan": manifest["plan"],
        "phase": manifest["phase"],
        "candidate": manifest["candidate"],
        "variants": result,
        "acceptance": acceptance(result[manifest["candidate"]]["overall"], manifest)
        if manifest["phase"] != "search"
        else None,
        "paired": {
            m: bootstrap(rows, "B4", "B3", m) for m in ("solved", "coverage", "recall_at_5")
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--cards", type=Path, default=ROOT / "tuning.json")
    parser.add_argument("--ratings", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    cards = load_cards(args.cards)
    manifest, rows = load_run(args.run, cards)
    if args.ratings:
        if manifest["phase"] == "search":
            parser.error("Ratings do not apply to search-only records")
        rows = apply_ratings(rows, cards, args.ratings)
    write_json(args.out, report(manifest, rows))


if __name__ == "__main__":
    main()
