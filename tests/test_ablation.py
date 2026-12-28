from __future__ import annotations

import gzip
from collections import Counter

import numpy as np
import pytest

from evaluation.ablation import EXPERIMENTS, order, summarize
from evaluation.cards import load_cards
from evaluation.code_encoder import mean_pool
from evaluation.inventory import write_json
from repomind.runner.profiles import canonical, checksum


def test_masked_pool_normalizes_each_document_and_excludes_padding():
    hidden = np.array([[[3, 0], [0, 4], [91, 42]], [[0, 1], [70, 0], [54, 6]]], dtype=np.float32)
    mask = np.array([[1, 1, 0], [1, 0, 0]], dtype=np.int64)
    pooled = mean_pool(hidden, mask)
    assert pooled.dtype == np.float32
    np.testing.assert_allclose(pooled, [[0.6, 0.8], [0, 1]])
    with pytest.raises(ValueError):
        mean_pool(hidden, mask[:1])
    with pytest.raises(ValueError):
        mean_pool(hidden, mask * 0)
    with pytest.raises(ValueError):
        mean_pool(hidden * 0, mask)


@pytest.mark.parametrize("experiment", EXPERIMENTS)
def test_all_arms_see_identical_cards_in_a_predeclared_order(experiment):
    cards = load_cards()
    planned = order(experiment, cards)
    assert planned == order(experiment, cards)
    assert Counter((q.id, setting) for q, setting in planned) == Counter(
        (q.id, setting) for setting in EXPERIMENTS[experiment] for q in cards
    )


def test_ablation_rejects_replaced_journal(tmp_path):
    cards = load_cards()
    write_json(
        tmp_path / "run.json",
        {
            "experiment": "encoders",
            "data": checksum(canonical([q.model_dump(mode="json") for q in cards])),
        },
    )
    rows = []
    for i, (q, variant) in enumerate(order("encoders", cards), 1):
        rows.append(
            {
                "sequence": i,
                "id": q.id,
                "repo": q.repo,
                "language": q.language,
                "variant": variant,
                "first": [],
                "audit": {},
                "duration_ms": 42,
                "recall_at_5": 0 if q.answerable else None,
            }
        )

    def save():
        (tmp_path / "measurements.jsonl.gz").write_bytes(
            gzip.compress(b"\n".join(canonical(row) for row in rows))
        )

    save()
    summary = summarize(tmp_path)
    assert summary["code"]["overall"]["eligible"] == 24
    assert summary["qwen"]["language"]["ru"]["attempts"] == 15
    rows[0]["recall_at_5"] = 1
    save()
    with pytest.raises(ValueError, match="Journal"):
        summarize(tmp_path)
    rows.pop(0)
    save()
    with pytest.raises(ValueError):
        summarize(tmp_path)
