"""Reproducible nearest-rank percentiles. Keep failed observations in the denominator."""

from __future__ import annotations

import json
import math
from collections import Counter
from pathlib import Path
from statistics import median
from typing import Any

type Data = dict[str, Any]
TARGET_MS = {
    "first": 1_000,
    "read": 500,
    "search": 2_000,
    "direct": 15_000,
    "complex": 45_000,
    "cold": 300_000,
}
COUNTS = {"read": 100, "search": 100, "direct": 100, "complex": 100, "cold": 20}
USAGE = ("generations", "tools", "input_tokens", "cached_tokens", "output_tokens", "microdollars")


def distribution(values: list[float]) -> Data:
    ordered = sorted(values)
    return {
        "n": len(ordered),
        "median_ms": median(ordered) if ordered else None,
        "p95_ms": ordered[math.ceil(0.95 * len(ordered)) - 1] if ordered else None,
        "max_ms": ordered[-1] if ordered else None,
    }


def _timings(rows: list[Data], field: str) -> Data:
    return distribution([r[field] for r in rows if r.get(field) is not None])


def summarize(rows: list[Data], expected: tuple[str, ...]) -> Data:
    """A missing observation or a small pilot cannot certify a latency target."""
    groups: dict[str, Data] = {}
    for kind in expected:
        subset = [r for r in rows if r["kind"] == kind]
        good = [r for r in subset if not r.get("error")]
        failed = [r for r in subset if r.get("error")]
        timings = _timings(good, "elapsed_ms")
        groups[kind] = {
            "requested": len(subset),
            "completed": len(good),
            "errors": dict(Counter(r["error"] for r in failed)),
            "answers": dict(Counter(r["answer_status"] for r in subset if r.get("answer_status"))),
            "generation": dict(Counter(r["generation"] for r in subset if r.get("generation"))),
            "unreported_calls": sum(r.get("unreported_calls", 0) for r in subset),
            "model_only": _timings(
                [r for r in good if r.get("generation") == "model"], "elapsed_ms"
            ),
            "all": _timings(subset, "elapsed_ms"),
            "success": timings,
            "failed": _timings(failed, "elapsed_ms"),
            "server": _timings(subset, "server_ms"),
            "queue": _timings(subset, "queue_ms"),
            "origin": _timings(subset, "external_ms"),
            "result_read": _timings(subset, "result_read_ms"),
            "usage": {k: sum(row.get("usage", {}).get(k, 0) for row in subset) for k in USAGE},
            "target_ms": TARGET_MS[kind],
            "passed": timings["p95_ms"] <= TARGET_MS[kind]
            if timings["n"] >= COUNTS[kind]
            else None,
        }
    operations = [r for r in rows if r["kind"] in {"cold", "direct", "complex"}]
    first = _timings(operations, "first_ms")
    first["target_ms"] = TARGET_MS["first"]
    first["missing"] = len(operations) - first["n"]
    first["passed"] = (
        first["p95_ms"] <= TARGET_MS["first"] and not first["missing"]
        if first["n"]
        and len(operations)
        >= sum(COUNTS[k] for k in expected if k in {"cold", "direct", "complex"})
        else None
    )
    failed_count = sum(bool(r.get("error")) for r in rows)
    complete = all(group["requested"] >= COUNTS[k] for k, group in groups.items())
    return {
        "samples": len(rows),
        "complete_counts": complete,
        "failures": failed_count,
        "technical_fraction": failed_count / len(rows) if rows else None,
        "below_two_percent": failed_count / len(rows) < 0.02 if complete and rows else None,
        "first": first,
        "groups": groups,
    }


def report(folder: Path) -> Data:
    config = json.loads((folder / "manifest.json").read_bytes())
    rows = [json.loads(line) for line in (folder / "samples.jsonl").read_bytes().splitlines()]
    if any(
        row.get("seq") != i or row["kind"] not in config["groups"] for i, row in enumerate(rows, 1)
    ):
        raise ValueError("Missing or unexpected observation")
    result = summarize(rows, tuple(config["groups"]))
    return {**result, "path": config["path"], "interrupted": len(rows) != config["planned"]}


def write(path: Path, data: Data) -> None:
    path.write_text(
        json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )


class Journal:
    def __init__(self, folder: Path, config: Data):
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=False)
        self.count = 0
        self.total = config["planned"]
        write(folder / "manifest.json", config)
        (folder / "samples.jsonl").touch()

    def save(self, row: Data) -> None:
        self.count += 1
        with (self.folder / "samples.jsonl").open("a", encoding="utf-8", newline="\n") as out:
            out.write(
                json.dumps(
                    {**row, "seq": self.count}, ensure_ascii=False, sort_keys=True, allow_nan=False
                )
                + "\n"
            )
        print(  # noqa: T201
            self.count,
            "/",
            self.total,
            row["kind"],
            row.get("error", "ok"),
            row["elapsed_ms"],
            flush=True,
        )

    def finish(self) -> None:
        write(self.folder / "report.json", report(self.folder))
