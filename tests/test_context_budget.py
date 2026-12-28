from __future__ import annotations

import json

import pytest

from repomind.agent.context import conversation_context, source_cost
from repomind.agent.evidence import EvidenceBook
from repomind.agent.workflow import analyze
from tests.test_agent import answer, fact, retriever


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


def test_direct_read_keeps_a_multiline_header_and_executable_body_separate(db):
    source = (
        "def duration(\n    days: int,\n) -> int:\n"
        '    """Time interval.\n'
        + "    Unrelated example.\n" * 25
        + '    """\n    return days * 24\n'
    )
    engine = retriever(db, {"timebox.py": source, "README.md": "Example for duration()."})

    class Model:
        def generate(self, payload, *args, **kwargs):
            self.received = payload["sources"]
            key = next(
                key
                for block in self.received
                for key, (first, last) in block["ranges"].items()
                if first <= 31 <= last
            )
            return answer(fact("duration multiplies days by 24.", key))

    generator = Model()
    result = analyze(engine, "Where does duration() convert days?", generator=generator)
    assert "Unrelated example" not in repr(generator.received)
    assert "days: int" in repr(generator.received) and "return days * 24" in repr(
        generator.received
    )
    assert result.answer["status"] == "answered"
    assert any(item.get("origin") == "static" for item in result.answer["claims"])
    refs = result.answer["evidence"]
    assert any(item["start_line"] == 1 for item in refs)
    assert any(item["start_line"] == 31 for item in refs)
    analyze(engine, "Show examples from the duration() docstring.", generator=generator)
    assert "Unrelated example" in repr(generator.received)


def test_fully_read_qualified_method_does_not_need_another_model_search(db):
    source = "class Pricing:\n    def quote(self, total):\n        return total * 2\n"
    engine = retriever(db, {"prices.py": source})

    class Model:
        def generate(self, payload, allowed, *, correction=None):
            self.allowed = allowed
            block = payload["sources"][0]
            assert "return total * 2" in "\n".join(block["lines"])
            return answer(fact("Pricing.quote returns total * 2.", next(iter(block["ranges"]))))

    model = Model()
    for q in ["How does Pricing.quote calculate the price?", "Что возвращает Pricing.quote?"]:
        analyze(engine, q, mode="ask", generator=model)
        assert not model.allowed
    for q in [
        "What does Pricing.quote return and who uses it?",
        "What do the Pricing.quote docs say?",
    ]:
        analyze(engine, q, mode="ask", generator=model)
        assert "search_code" in model.allowed
