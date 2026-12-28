from __future__ import annotations

import json

import pytest

from repomind.agent.context import conversation_context, source_cost
from repomind.agent.evidence import EvidenceBook
from repomind.agent.workflow import analyze
from tests.test_agent import retriever


def encoded(data):
    return len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode())


def test_history_shares_a_single_budget_with_earlier_selections():
    pairs = [
        {
            "question": 'Если "готово", что тогда?\n' * 16,
            "summary": "Проверка факта " * 36,
            "symbol": f"module.step_{i}",
            "mode": "ask",
            "evidence_ids": ["obsolete-id"],
        }
        for i in range(6)
    ]
    earlier = "ask root.call " * 20
    history, summary = conversation_context(pairs, earlier, 1500)
    assert [row["symbol"] for row in history] == [f"module.step_{i}" for i in range(2, 6)]
    assert summary and earlier.endswith(summary)
    assert all(row["question"] and row["summary"] for row in history)
    assert "obsolete-id" not in repr(history)
    assert encoded({"history": history, "earlier_selections": summary}) <= 1500
    assert conversation_context(pairs, earlier, 1) == ([], "")


@pytest.mark.parametrize("limit", [128, 300, 1500, 4000])
def test_small_limits_drop_old_pairs_and_preserve_complete_identifiers(limit):
    pairs = [
        {"mode": "ask", "question": "why", "summary": "simple", "symbol": f"module.{i}"}
        for i in range(5)
    ]
    history, summary = conversation_context(pairs, "", limit)
    assert history and not summary and len(history) <= 4
    assert [p["symbol"] for p in history] == [p["symbol"] for p in pairs[-len(history) :]]
    assert encoded({"history": history}) <= limit


def test_source_budget_counts_multibyte_text_and_escaped_line_breaks_once(db):
    c = retriever(db, {"m.py": 'def send():\n    return "кофе"\n# tail'}).corpus
    budget = source_cost('1 def send():\n2     return "кофе"\n')
    book = EvidenceBook(c, count=source_cost, limit=budget)
    assert book.add(c, "m.py", 1, 1)
    assert book.add(c, "m.py", 1, 2)
    assert book.consumed == budget
    assert book.add(c, "m.py", 2, 2)
    assert book.consumed == budget
    assert book.add(c, "m.py", 2, 3) is None and book.trimmed


def test_oversize_literal_never_reaches_a_generator(db):
    source = 'def lookup():\n    return "' + "ж" * 5500 + '"'
    engine = retriever(db, {"lib.py": source})

    class Model:
        def generate(self, payload, *args, **kwargs):
            pytest.fail("No source could be transmitted within the budget")

    out = analyze(engine, "Where is lookup() defined?", generator=Model())
    assert out.answer["status"] == "insufficient_evidence"
    assert out.usage["source_tokens"] == 0 and out.usage["stop"] == "CONTEXT_LIMIT"
