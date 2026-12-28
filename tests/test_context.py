from __future__ import annotations

from repomind.agent.evidence import EvidenceBook
from repomind.agent.workflow import analyze
from repomind.search.retrieval import exact_symbols, name_weight
from tests.test_agent import retriever


def test_only_concrete_overload_is_selected(db):
    engine = retriever(
        db,
        {
            "src/lib/parse.py": """\
from typing import overload
@overload
def decode(x: int) -> str: ...
@overload
def decode(x: str) -> str: ...
def decode(x): return str(x)
""",
            "src/lib/__init__.py": "from .parse import decode as read",
            "examples/old.py": "def read(x): return x",
        },
    )
    q = "Where does lib.read handle a number?"
    symbols = exact_symbols(engine.corpus, q)
    assert [s.start_line for s in symbols if s.name == "decode"] == [6]
    result = analyze(engine, q)
    assert result.selected == symbols[0].id and result.answer["status"] == "answered"
    assert result.answer["evidence"][0]["start_line"] == 6
    assert name_weight("How does a session choose?", "session") < name_weight(
        "How does session() choose?", "session"
    )


def test_concrete_module_relationship_has_import_usage_and_definition(db):
    engine = retriever(
        db,
        {
            "src/pkg/transport.py": "class Adapter: pass",
            "src/pkg/api.py": "from .transport import Adapter\n\ndef new():\n    return Adapter()",
        },
    )
    out = analyze(engine, "Explain the architecture of the API and transport modules.")
    assert out.answer["status"] == "answered"
    graph = out.answer["graph"]
    assert {e["type"] for e in graph["edges"]} == {"calls", "imports"}
    selected = out.answer["claims"][0]["evidence_ids"]
    original = [e for e in out.answer["evidence"] if e["id"] in selected]
    assert {(e["path"], e["start_line"]) for e in original} == {
        ("src/pkg/api.py", 1),
        ("src/pkg/api.py", 3),
        ("src/pkg/transport.py", 1),
    }


def test_diagram_evidence_does_not_displace_generation_context(db):
    engine = retriever(db, {"x.py": "def first(): return second()\n\ndef second(): return 42"})
    c = engine.corpus
    first = c.resolve("first")[0]
    second = c.resolve("second")[0]
    book = EvidenceBook(c)
    chosen = book.definition(c, first)
    book.diagram(c.outgoing[first.id])
    assert book.diagram_only
    assert len(book.blocks()) == 1 and chosen in book.blocks()[0]["ranges"]
    assert not any(key in book.blocks()[0]["ranges"] for key in book.diagram_only)
    for eid in book.diagram_only:
        assert book.public(eid)["snapshot_id"] == c.id
    # Reading an initially incidental range promotes it to a valid source for the model.
    new = book.definition(c, second)
    assert new not in book.diagram_only and new in book.blocks()[-1]["ranges"]


def test_plan_reads_enclosing_test_and_assertions(db):
    engine = retriever(
        db,
        {
            "src/shop.py": "def charge(price): return price",
            "tests/test_shop.py": """\
from shop import charge

def test_charge():
    def via_callback():
        return charge(3)
    result = via_callback()
    assert result == 3
""",
        },
    )
    out = analyze(engine, "Propose a new parameter for charge", mode="plan")
    assert out.answer["status"] == "answered"
    assert any(
        e["path"] == "tests/test_shop.py" and e["start_line"] == 3 and e["end_line"] == 7
        for e in out.answer["evidence"]
    )
    assert "find_tests" in [t["name"] for t in out.audit["tools"]]


def test_requested_edit_outweighs_docstring_and_unrelated_early_hunks(db):
    def files(value):
        return {
            "pkg.py": f"FLAG={value}\n"
            + "\n" * 140
            + "class Cart:\n    def total(self):\n"
            + '        """\n'
            + f"        result {value}\n" * 98
            + '        """\n'
            + f"        return {value}\n",
            "other.py": f"def something(): return {value}",
        }

    base = retriever(db, files(1), "a" * 40).corpus
    target = retriever(db, files(2), "b" * 40)
    out = analyze(target, "Compare Cart.total", mode="compare", base=base)
    assert len(out.changes) == 2
    for side in ("base", "target"):
        assert any(
            e["side"] == side
            and e["path"] == "pkg.py"
            and e["start_line"] > 200
            and e["end_line"] == 244
            for e in out.answer["evidence"]
        )
