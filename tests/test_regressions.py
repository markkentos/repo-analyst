import pytest

from evaluation.cards import load_cards
from evaluation.regressions import compare, stage


def row(card):
    return {
        "id": card.id,
        "variant": "B4",
        "repeat": 1,
        "rating": "sample",
        "sequence": 1,
        "status": "success",
        "error": None,
        "success": 1,
        "reasons": [],
        "broken": [],
        "recall_at_5": 0.5,
        "coverage": 1.0,
        "cited_facts": [True],
        "context": [],
        "usage": {"generations": 1},
    }


def test_regression_includes_previous_context_and_same_versions():
    cards = load_cards()
    left = row(next(c for c in cards if c.base_sha))
    right = {**left, "rating": "bad", "reasons": ["version"], "success": 0}
    assert not compare([left], [left], cards)
    (record,) = compare([left], [right], cards)
    assert record["issues"] == ["version", "lost_answer"]
    assert record["first_suspected_stage"] == "generation" and record["base"] != record["sha"]
    assert record["previous"]["rating"] == "sample"
    assert record["current"]["rating"] == "bad"
    assert stage(left, {**right, "broken": ["evidence-1"]}) == "verification"
    assert stage(left, {**right, "coverage": 0.5}) == "context"
    assert stage(left, {**right, "coverage": 0, "recall_at_5": 0}) == "retrieval"
    with pytest.raises(ValueError):
        compare([left], [], cards)
    with pytest.raises(ValueError):
        compare([left, left], [left], cards)
