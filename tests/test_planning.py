from __future__ import annotations

import pytest

from repomind.agent.design import requested_parameter
from repomind.agent.workflow import analyze
from tests.test_agent import answer, retriever


def content(out):
    claims = out.answer["claims"]
    assert out.mode == "plan" and out.answer["goal"]
    references = {row["id"] for row in out.answer["evidence"]}
    assert all(0 < len(item["evidence_ids"]) <= 16 for item in claims)
    assert all(set(item["evidence_ids"]) <= references for item in claims)
    return "\n".join(row["text"] for row in claims)


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Add an optional parameter called unique_only", "unique_only"),
        ("Измени флаг с именем end_marker", "end_marker"),
        ("Параметр `порядок`", None),
        ("optional flag to accept duplicates", None),
        ("parameter for charge", None),
        ("add a parameter class", None),
    ],
)
def test_requested_option_is_a_python_name(question, expected):
    assert requested_parameter(question) == expected


def test_composite_uniqueness_uses_the_entire_stored_record(db):
    engine = retriever(
        db,
        {
            "m.py": """\
def remember(entries, topic, key, revision):
    entries.append((topic, key, revision))
def store(entries, data):
    remember(entries, *data)
    remember(entries, *data)
""",
            "tests/test_store.py": """\
from m import remember
def test_remember():
    items = []
    remember(items, "a", 1, 2)
    assert len(items) == 1
""",
        },
    )
    q = "Propose adding an optional flag named distinct to prevent duplicates in remember."
    out = analyze(engine, q, mode="plan")
    text = content(out)
    assert "distinct=False" in text
    assert "if not distinct or (topic, key, revision) not in entries" in text
    assert "Vary one field" in text and "two entries by default" in text
    assert "test_remember" in text
    assert text.count("m.py · store") == 1
    assert all(c["kind"] == "proposal" for c in out.answer["claims"][1:])
    existing = analyze(
        engine, "Propose a flag topic to prevent duplicates in remember", mode="plan"
    )
    assert "topic=False" not in content(existing)
    assert any("already has topic" in s for s in existing.answer["limitations"])
    no_change = analyze(
        engine, "Prevent duplicates in remember without changing the signature", mode="plan"
    )
    assert "keyword-only" not in content(no_change)


def test_partial_summary_keeps_the_exact_edit_site_and_tests(db):
    engine = retriever(
        db,
        {
            "queue.py": "def add_item(items, entry):\n    items.append(entry)",
            "tests/test_queue.py": "from queue import add_item\ndef test_add_item():\n    add_item([], 10)",
        },
    )

    class Model:
        def generate(self, payload, *args, **kwargs):
            key = next(iter(payload["sources"][0]["ranges"]))
            return answer(
                {"kind": "proposal", "text": "Add deduplicate to add_item.", "evidence_ids": [key]}
            )

    out = analyze(
        engine, "Добавьте в add_item флаг для подавления повторов", mode="plan", generator=Model()
    )
    text = content(out)
    assert "if not deduplicate or entry not in items" in text
    assert "только по имени" in text
    assert "две записи" in text
    assert "Проверьте стоимость поиска" in text
    assert any(row.get("origin") == "static" for row in out.answer["claims"])


def test_ambiguous_or_unrelated_writes_do_not_trigger_a_specific_edit(db):
    source = """\
def save(records, seen, key):
    records.append(key)
    seen.append(key)

def mark(records, key):
    records.append(key)
"""
    engine = retriever(db, {"m.py": source})
    for question in [
        "Propose a flag to skip duplicates in save",
        "Propose a new parameter for mark",
        "Propose a suffix in mark",
    ]:
        out = analyze(engine, question, mode="plan")
        assert "deduplicate=False" not in content(out)
        assert "suffix=None" not in content(out)


def test_early_stop_after_update_preserves_none_and_side_effects_by_default(db):
    engine = retriever(
        db,
        {
            "m.py": """\
def apply_rules(rules, total, **context):
    for rule in rules:
        updated = rule(total, **context)
        if updated is not None:
            total = updated
    return total

def sum_rules(rules, total):
    for rule in rules:
        updated = rule(total)
        if updated:
            total = updated
    return total
"""
        },
    )
    out = analyze(
        engine, "Propose an optional early exit after the first result of apply_rules", mode="plan"
    )
    text = content(out)
    assert "stop_after_first=False" in text and "updated is not None" in text
    assert "after total = updated" in text and "Expect B by default" in text
    assert "expect A and no call" in text and "zero" in text
    assert "proposed new file" in text
    assert not any(e["path"].startswith("tests/") for e in out.answer["evidence"])
    assert any("arbitrary keyword" in s for s in out.answer["limitations"])
    other = analyze(
        engine, "Propose an optional early exit after the first result of sum_rules", mode="plan"
    )
    assert "stop_after_first=False" not in content(other)


def test_configurable_literal_keeps_the_outer_switch_and_the_output_type(db):
    engine = retriever(
        db,
        {
            "packet.py": """\
def encode(value, terminate=True):
    if terminate:
        if isinstance(value, str):
            value += '!'
        else:
            value += b'!'
    return value
"""
        },
    )
    out = analyze(engine, "Propose a suffix parameter named tail for encode.", mode="plan")
    text = content(out)
    assert "tail=None" in text and "terminate=False" in text
    assert "keeps '!' for str and b'!' for bytes" in text
    assert "b'x' with tail=b'|' → b'x|'" in text
    assert "TypeError" in text
    before = engine.corpus.read("packet.py", 1, 7)
    assert "tail" not in before["text"] and before["text"].endswith("return value")
