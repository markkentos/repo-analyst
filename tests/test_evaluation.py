from __future__ import annotations

import random
from collections import Counter
from dataclasses import replace

import pytest
from pydantic import ValidationError

from evaluation.cards import Card, load_cards
from evaluation.coverage import Span, coverage, hit, inspect_answer
from evaluation.inventory import Bank
from evaluation.run import SEED, ordering, run_one
from repomind.errors import provider_error
from repomind.search.encoders import FeatureEncoder
from tests.http import F


def test_reproducible_balanced_design():
    cards = load_cards(projects=3)
    assert len(cards) == 30 and sum(q.answerable for q in cards) == 24
    assert {q.repo for q in cards} == {"pallets/flask", "pallets/click", "psf/requests"}
    for mode, repetitions in (("tuning", 5), ("minimal", 1), ("paired", 2), ("full", 15)):
        order = ordering(cards, mode, SEED)
        assert Counter(q.id for q, *_ in order) == {q.id: repetitions for q in cards}
        assert order == ordering(cards, mode, SEED)
        assert order != ordering(cards, mode, 8)
    compare = next(c for c in cards if c.scenario == "compare").model_dump()
    del compare["facts"][0]["any_of"][0][0]["sha"]
    with pytest.raises(ValidationError):
        Card.model_validate(compare)


def test_interval_union_requires_exact_repo_and_commit():
    target = Span("org/project", "a" * 40, "folder/mod.py", 3, 9)
    head = replace(target, end=5)
    tail = replace(target, start=6)
    assert hit(target, [tail, head])
    for change in (
        {"repo": "org/other"},
        {"sha": "b" * 40},
        {"path": "mod.py"},
        {"start": 7},
        {"end": 8},
    ):
        assert not hit(target, [replace(tail, **change), head])
    rng = random.Random(23)
    for _ in range(500):
        spans = [
            replace(target, start=rng.randint(1, 12), end=rng.randint(1, 12))
            for _ in range(rng.randrange(8))
        ]
        reference = {i for loc in spans for i in range(loc.start, loc.end + 1)}
        assert hit(target, spans) == set(range(3, 10)).issubset(reference)


def demo():
    return Card.model_validate(
        {
            "id": "example",
            "repo": F.repo,
            "sha": F.sha,
            "language": "en",
            "scenario": "impact",
            "question": "What calls total?",
            "answerable": True,
            "facts": [
                {
                    "claim": "join",
                    "any_of": [
                        [
                            {"path": "one.py", "start": 1, "end": 1},
                            {"path": "one.py", "start": 20, "end": 21},
                        ]
                    ],
                },
                {
                    "claim": "or",
                    "any_of": [
                        [{"path": "two.py", "start": 8, "end": 9}],
                        [{"path": "check.py", "start": 7, "end": 7}],
                    ],
                },
            ],
        }
    )


def test_alternatives_and_dedup_before_cutoff():
    card = demo()

    def row(path, lo, hi):
        return {"repo": F.repo, "sha": F.sha, "path": path, "start": lo, "end": hi}

    shown = [row("one.py", 20, 21)] * 6 + [row("check.py", 7, 7)]
    assert coverage(card, shown, top=5) == 0.5
    shown.append(row("one.py", 1, 1))
    assert coverage(card, shown, top=5) == 1
    assert coverage(card, [*shown[:-1], {**shown[-1], "clipped": True}]) == 0.5
    assert coverage(card, []) == 0
    assert coverage(load_cards()[-1], []) is None


def test_logged_failure_has_initial_retrieval_and_only_shown_ranges(site, db):
    bank = Bank(db)

    class Provider:
        def __init__(self, usage, left):
            self.usage = usage

        def generate(self, payload, allowed, *, correction=None):
            assert not {"facts", "edges", "distractors"} & payload.keys()
            self.usage["generations"] += 1
            raise provider_error()

    card = demo()
    case = run_one(bank, card, "B3", FeatureEncoder(), None, phase="model", client_factory=Provider)
    assert case["status"] == "failed" and case["error"] == "PROVIDER_UNAVAILABLE"
    assert case["first"] and case["context"] and case["tools"][0]["name"] == "search_code"
    assert case["inputs"][-1]["shown"] == case["context"]
    second = run_one(bank, card, "B4", FeatureEncoder(), None, phase="static")
    assert second["first"] == case["first"]
    assert second["answer"] and not second["broken"]
    second["answer"]["evidence"][0]["url"] = "https://github.com/x/y/blob/main/wrong.py"
    assert "evidence-0" in inspect_answer(bank, card, second["answer"])


def test_each_variant_sees_the_same_diff(site, db):
    bank = Bank(db)
    card = demo().model_copy(
        update={"scenario": "compare", "question": "Compare total", "base_sha": F.base_sha}
    )
    logs = [
        run_one(bank, card, v, FeatureEncoder(), None, phase="static")
        for v in ("B0", "B1", "B2", "B3", "B4")
    ]
    for item in logs:
        assert item["first"] and not item["broken"]
        assert {loc["sha"] for loc in item["context"]} == {F.base_sha, F.sha}
        assert [x["name"] for x in item["tools"]][:2] == ["search_code", "get_diff"]
    assert all(item["context"] == logs[0]["context"] for item in logs)
