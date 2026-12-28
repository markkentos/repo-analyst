"""Keep a bounded set of missing, independently cited operations visible after synthesis."""

from __future__ import annotations

import re

from repomind.agent.evidence import verify
from repomind.agent.findings import Findings
from repomind.search.corpus import Data

_CODE = re.compile(
    r"\b(?:[a-zA-Z]\w*_\w+|__\w+__|[A-Z]{2,}\w*|[A-Z][a-z]+\w*[A-Z]\w*|"
    r"\w+(?=\()|\d{2,}|continue|break|assert|except|yield)\b"
)
_RECEIVER = re.compile(r"(?<![\w.])(?:[^\W\d]\w*\.)+[^\W\d]\w*(?=\s*\()")


def _covers(f: Findings, ids: list[str], key: str) -> bool:
    required = f.book.records[key]
    return any(
        (row := f.book.records[eid])["snapshot_id"] == required["snapshot_id"]
        and row["path"] == required["path"]
        and row["start_line"] <= required["start_line"]
        and row["end_line"] >= required["end_line"]
        for eid in ids
    )


def _discussed(f: Findings, item: Data, claims: list[Data]) -> bool:
    """Suppress a detail when both its ranges and its specific identifiers are already present."""
    matching = [
        claim
        for claim in claims
        if any(_covers(f, claim["evidence_ids"], key) for key in item["evidence_ids"])
    ]
    supplied = [key for claim in matching for key in claim["evidence_ids"]]
    if not all(_covers(f, supplied, key) for key in item["evidence_ids"]):
        return False
    text = " ".join(claim["text"] for claim in matching)
    if re.search(r"\b(?:first iteration|первой итерации)\b", item["text"], re.I) and not re.search(
        r"\b(?:first|перв\w+)\b", text, re.I
    ):
        return False
    if item["kind"] == "proposal":
        if re.search(r"keyword-only|только по имени", item["text"], re.I) and not re.search(
            r"keyword.only|\*,|только по имени|именованн\w* (?:параметр|аргумент)", text, re.I
        ):
            return False
        if re.search("план предполагает|design assumes", item["text"], re.I):
            return False
    names = set(_CODE.findall(item["text"])) | set(_RECEIVER.findall(item["text"]))
    names -= {"None", "True", "False", "self", "cls"}
    return all(re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text) for name in names)


def supplement(f: Findings, answer: Data) -> None:
    """Add separate static observations. Never rescue a refusal or upgrade a partial status."""
    if (
        f.tools.variant != "B4"
        or f.intent.short
        or not answer["claims"]
        or answer["status"] not in {"answered", "partial"}
    ):
        return
    graph = answer.get("graph")
    guarded = []
    if graph and f.intent.mode == "trace":
        guarded = [
            key
            for edge in graph["edges"]
            if edge["guards"]
            for key in edge["evidence_ids"]
            if not any(_covers(f, claim["evidence_ids"], key) for claim in answer["claims"])
        ]
    if not f.highlights and not guarded:
        return
    # Only independently verified observations enter the answer. A model cannot set origin.
    proof, _ = verify(f.draft(), f.book, f.intent.ru)
    priority = {item["text"]: weight for weight, item in f.highlights}
    candidates = []
    for index, item in enumerate(proof["claims"]):
        matched = [key for key in guarded if _covers(f, item["evidence_ids"], key)]
        weight = 10 if matched else priority.get(item["text"], 0)
        if not weight or _discussed(f, item, answer["claims"]):
            continue
        if matched:
            guarded = [key for key in guarded if key not in matched]
        candidates.append((-weight, index, item))
    limit = 5 if f.intent.mode == "plan" else 4
    chosen = sorted(candidates)[: max(0, min(limit, 32 - len(answer["claims"])))]
    used = {ev["id"] for ev in answer["evidence"]}
    for _, _, item in sorted(chosen, key=lambda row: row[1]):
        answer["claims"].append({**item, "origin": "static"})
        for key in item["evidence_ids"]:
            if key not in used:
                used.add(key)
                answer["evidence"].append(f.book.public(key))
