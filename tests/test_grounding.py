from __future__ import annotations

import json

from repomind.agent.evidence import EvidenceBook, verify
from repomind.agent.provider import _decode, _wire, response_schema
from repomind.agent.workflow import analyze
from tests.test_agent import answer, fact, retriever


def test_reject_invented_locations_tests_and_external_obligations(db):
    c = retriever(db, {"flow.py": "def main():\n    # See RFC 999\n    return 3"}).corpus
    book = EvidenceBook(c)
    src = book.add(c, "flow.py", 1, 3)
    raw = answer(
        fact("main in flow.py returns 3 on line 3.", src),
        fact("В flow.py на строках 1–3 есть main.", src),
        fact("There is a comment mentioning RFC 999.", src),
        fact("Also present in pkg/other.py.", src),
        fact("На строке 10 есть вызов функции.", src),
        fact("Lines 1-4 show main.", src),
        fact("Test test_missing verifies it.", src),
        fact("RFC 999 requires this return value.", src),
        fact("Реализация соответствует спецификации браузеров.", src),
        fact("The return value complies with the standard.", src),
    )
    raw["follow_up"] = "null"
    result, errors = verify(raw, book, False)
    assert result["claims"] == raw["claims"][:3]
    assert len(errors) == 7 and result["status"] == "partial"
    assert result["follow_up"] is None


def test_uncertain_call_must_name_the_exact_receiver_and_cite_the_guard(db):
    c = retriever(
        db, {"m.py": "def main(client):\n    if client:\n        return client.read()"}
    ).corpus
    book = EvidenceBook(c)
    body = book.add(c, "m.py", 1, 3)
    last = book.add(c, "m.py", 3, 3)
    out, errors = verify(
        answer(
            fact("If present, main calls client.read().", body),
            fact("main calls other.read().", body),
            fact("main calls read().", body),
            fact("main calls client.read().", last),
        ),
        book,
        False,
    )
    assert errors == ["claim-2", "claim-3", "claim-4"]
    assert out["claims"][0]["kind"] == "inference"
    assert "runtime" in out["limitations"][0]


def test_compare_rejects_reversing_entry_and_suspension(db):
    a = retriever(db, {"a.py": "def stream(c):\n    with c:\n        yield None"}).corpus
    b = retriever(
        db,
        {
            "a.py": """\
def stream(ctx, data):
    yield None
    with data, ctx:
        yield from data
"""
        },
        "b" * 40,
    ).corpus
    book = EvidenceBook(b, a)
    old = book.add(a, "a.py", 1, 3)
    new = book.add(b, "a.py", 1, 4)
    raw = answer(
        fact("In the old version the context is pushed before the sentinel yield.", old),
        fact("В новой версии вход в контексты происходит после yield None.", new),
        fact("The target version yields the sentinel before entering the two contexts.", new),
        fact("The base version yields the sentinel before entering the context.", old),
        fact("Both contexts are pushed before the sentinel yield.", new),
        fact("В целевой версии есть yield.", old),
        fact("The base version opens one context.", new),
        fact("Target enters 'with data, ctx' block before yielding None.", new),
    )
    result, errors = verify(raw, book, False)
    assert errors == ["claim-4", "claim-5", "claim-6", "claim-7", "claim-8"]
    assert result["claims"] == raw["claims"][:3]


def test_claim_cannot_cite_private_graph_neighbor(db):
    c = retriever(db, {"a.py": "def run(): return 1"}).corpus
    book = EvidenceBook(c)
    book.diagram([], roots=[c.resolve("run")[0].id])
    key = next(iter(book.diagram_only))
    out, _ = verify(answer(fact("run returns 1", key)), book, False)
    assert out["status"] == "insufficient_evidence" and not out["evidence"]
    assert book.add(c, "a.py", 1, 1) == key
    out, _ = verify(answer(fact("run returns 1", key)), book, False)
    assert out["status"] == "answered"


def test_source_order_compares_one_scope_with_separate_evidence(db):
    a = retriever(db, {"a.py": "def stream(ctx):\n    with ctx:\n        yield None"}).corpus
    engine = retriever(
        db, {"a.py": "def stream(ctx):\n    yield None\n    with ctx:\n        yield 1"}, "c" * 40
    )
    out = analyze(engine, "Compare stream and its yield order", base=a)
    proof = {item["id"]: item for item in out.answer["evidence"]}
    claims = {item["group"]: item for item in out.answer["claims"]}
    assert "with ctx → yield None" in claims["Base"]["text"]
    assert "yield None → with ctx" in claims["Target"]["text"]
    for label in ("Base", "Target"):
        assert {proof[e]["side"] for e in claims[label]["evidence_ids"]} == {label.lower()}


def test_highlight_final_write_of_conditional_value(db):
    c = retriever(
        db,
        {
            "a.py": """\
def move(obj):
    dest = obj.key
    if obj.key == "green":
        dest = "selected"
    obj.key = dest
"""
        },
    )
    result = analyze(c, "Where does move change green to selected?")
    assert any("obj.key = dest" in row["text"] for row in result.answer["claims"])


def test_navigation_aliases_cover_only_shown_ranges():
    payload = {
        "mode": "trace",
        "question": "How does main reach the adapter?",
        "language": "en",
        "sources": [
            {
                "path": "app.py",
                "side": "target",
                "ranges": {"left": [1, 2], "right": [2, 4], "narrow": [3, 3], "inside": [1, 1]},
                "lines": ["1 a", "2 b", "3 c", "4 d"],
            }
        ],
        "hints": [
            {"text": "first and third", "evidence_ids": ["inside", "narrow"]},
            {"text": "hidden", "evidence_ids": ["missing"]},
        ],
    }
    wire, aliases = _wire(payload, False)
    assert "hidden" not in json.dumps(wire)
    assert list(wire)[-2:] == ["language", "question"]
    assert wire["source_notes"] == [["first and third", ["s1", "s2"]]]
    assert aliases == {"s1": "left", "s2": "right"}
    assert "inside" not in json.dumps(wire)
    raw = answer(fact("Example", "s2", "left", "s3"))
    assert _decode(raw, aliases)["claims"][0]["evidence_ids"] == ["right", "", ""]


def test_model_schema_preserves_proposals_and_citation_budget():
    plan = response_schema([], ["s1"], mode="plan", compact=True)["properties"]
    assert "tool" not in plan and plan["claims"]["maxItems"] == 3
    claim = plan["claims"]["items"]["properties"]
    assert claim["kind"]["enum"] == ["proposal"]
    assert claim["evidence_ids"]["minItems"] == 1
    assert claim["evidence_ids"]["items"]["enum"] == ["s1"]
    ask = response_schema(["read_source"], ["s1"], mode="ask")["properties"]
    assert ask["tool"]["enum"] == ["", "read_source"]
    assert "maxItems" not in ask["claims"]
    assert ask["claims"]["items"]["properties"]["kind"]["enum"] == ["fact", "inference"]


def test_signature_edit_alone_does_not_establish_a_failed_import(db):
    c = retriever(db, {"m.py": "from .helper import choose"}).corpus
    book = EvidenceBook(c)
    key = book.add(c, "m.py", 1, 1)
    claims = answer(
        fact("Changing a signature does not break the import.", key),
        fact("The import would break because the signature changes.", key),
        fact("Смена сигнатуры сломает импорт.", key),
    )
    out, issues = verify(claims, book, False)
    assert issues == ["claim-2", "claim-3"]
    assert out["claims"] == claims["claims"][:1]


def test_supplement_reports_missing_operations_but_never_turns_a_refusal_into_success(db):
    engine = retriever(
        db,
        {
            "p.py": "def pay(): return 10\ndef order(): return pay()",
            "tests/test_p.py": "from p import pay\ndef test_amount():\n    assert pay() == 10",
        },
    )

    class Model:
        def __init__(self, use_source=True):
            self.use_source = use_source

        def generate(self, payload, *args, **kwargs):
            if not self.use_source:
                return {
                    "status": "insufficient_evidence",
                    "claims": [],
                    "limitations": ["Missing data."],
                }
            key = next(iter(payload["sources"][0]["ranges"]))
            return answer(fact("The code defines pay.", key))

    question = "Which callers would a change in pay affect?"
    out = analyze(engine, question, mode="impact", generator=Model())
    added = [row for row in out.answer["claims"] if row.get("origin") == "static"]
    assert any("assert pay() == 10" in row["text"] for row in added)
    refs = {row["id"] for row in out.answer["evidence"]}
    assert all(set(row["evidence_ids"]) <= refs for row in added)
    refused = analyze(engine, question, mode="impact", generator=Model(False))
    assert refused.answer["status"] == "insufficient_evidence"
    assert not refused.answer["claims"]
