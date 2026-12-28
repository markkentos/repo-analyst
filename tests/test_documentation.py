from __future__ import annotations

import pytest

from repomind.agent.workflow import analyze
from tests.test_agent import answer, fact, retriever


def discrepancies(result):
    return [
        item
        for item in result.answer["claims"]
        if item.get("group") in {"Discrepancy", "Расхождение"}
    ]


def test_default_mismatch_has_two_narrow_verified_sources(db):
    engine = retriever(
        db,
        {
            "lib.py": "def collect(limit=15):\n    return range(limit)",
            "README.md": "# Library\n\nIn `collect()` the `limit` defaults to 30.\n",
        },
    )
    out = analyze(
        engine,
        "Compare the README with the implementation of collect(). What is the default limit?",
    )
    assert out.mode == "ask" and out.answer["status"] == "answered"
    (item,) = discrepancies(out)
    assert "limit" in item["text"] and "30" in item["text"] and "15" in item["text"]
    refs = {row["id"]: row for row in out.answer["evidence"]}
    doc, actual = [refs[key] for key in item["evidence_ids"]]
    assert (doc["path"], doc["start_line"], doc["end_line"]) == ("README.md", 3, 3)
    assert (actual["path"], actual["start_line"]) == ("lib.py", 1)
    assert doc["sha"] == actual["sha"]


def test_missing_documented_return_survives_synthesis(db):
    engine = retriever(
        db,
        {
            "source.py": 'def is_active():\n    """Возвращает True."""\n    return False',
        },
    )

    class Model:
        def generate(self, payload, *args, **kwargs):
            key = next(iter(payload["sources"][0]["ranges"]))
            return answer(fact("Функция is_active определена в source.py.", key))

    out = analyze(engine, "Сравни документацию и код is_active().", generator=Model())
    (item,) = discrepancies(out)
    assert item["origin"] == "static" and "True" in item["text"] and "False" in item["text"]
    refs = {row["id"]: row for row in out.answer["evidence"]}
    assert [refs[key]["start_line"] for key in item["evidence_ids"]] == [2, 3]


def test_documented_negative_default_and_quoted_literals(db):
    engine = retriever(
        db,
        {
            "tasks.py": '''def batch(count=-1, label="rapid"):
    """count по умолчанию -1.
    label defaults to 'rapid'.
    """
    return count, label''',
        },
    )
    out = analyze(engine, "Как в документации batch() заданы count и label?")
    assert not discrepancies(out)
    notes = [c for c in out.answer["claims"] if c.get("group") == "Документация"]
    assert len(notes) == 2 and "-1" in notes[0]["text"]


@pytest.mark.parametrize(
    "line",
    [
        "Example use of fetch() with default limit 9.",
        "In the previous version of fetch(), limit defaults to 9.",
        "fetch(limit=9)",
        "In fetch(), size defaults to 9.",
        "In fetch(), limit defaults to 9 if the list is empty.",
        "fetch() returns 9.",
        "fetchall() limit defaults to 9.",
    ],
)
def test_examples_qualified_statements_other_names_and_conditional_returns_are_not_conflicts(
    db, line
):
    engine = retriever(
        db,
        {
            "lib.py": "def fetch(limit=2):\n    if limit:\n        return 2\n    return 3",
            "README.md": line,
        },
    )
    out = analyze(engine, "What does the README say about fetch() and its limit?")
    assert not discrepancies(out)


def test_do_not_join_ambiguous_documentation_to_a_specific_module(db):
    engine = retriever(
        db,
        {
            "db.py": "def fetch(limit=2): return limit",
            "web.py": "def fetch(limit=5): return limit",
            "README.md": "For fetch() the limit defaults to 5.",
        },
    )
    assert not discrepancies(analyze(engine, "What default limit is documented for db.fetch()?"))
