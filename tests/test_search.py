from __future__ import annotations

import pytest

from repomind.search.corpus import Corpus, CorpusCache
from repomind.search.encoders import FeatureEncoder
from repomind.search.graph import local_graph, related_tests, trace_paths, walk
from repomind.search.overview import overview
from repomind.search.retrieval import Retriever, rrf
from repomind.store.blobs import storage
from repomind.store.schema import Repository
from tests.conftest import seed


@pytest.fixture
def corpus(db):
    snapshot = seed(
        db,
        {
            "README.md": "# Shop\n\nA small shop that maintains order totals.\n",
            "src/shop/__init__.py": "from .cart import total\n",
            "src/shop/cart.py": """\
def tax(order):
    return order.tax

def total(order):
    return order.price + tax(order)

def other(order):
    return tax(order)

def dispatch(order):
    if order:
        return total(order) or other(order)
    return dispatch(None)
""",
            "tests/test_cart.py": "from shop.cart import total\ndef test_total():\n    assert total(1) == 1",
            "tests/test_fake.py": "def total(order): return 1\n",
            "site.ts": "const sumOfOrder = 0",
        },
    )
    with db.transaction() as session:
        repo = session.get(Repository, snapshot.repo_id)
    return Corpus(db, storage(db.settings), snapshot, repo)


def test_rrf_ties_and_rank_origin(corpus):
    a, b, c = list(corpus.fragments)[:3]
    result = rrf({"lexical": [a, b, a, c], "exact": [b, a]}, corpus.fragments)
    assert result[0][1] == pytest.approx(1 / 61 + 1 / 62)
    assert [row[0] for row in result] == [a, b, c]
    assert rrf({"exact": [b], "lexical": [a]}, corpus.fragments)[0][0] == b


def test_retrieval_variants_and_recovery(corpus):
    engine = Retriever(corpus, FeatureEncoder())
    assert engine.run("total").fragments[0].symbol == "shop.cart.total"
    assert engine.run("test_total").fragments[0].role == "test"
    text = engine.run("Где итог заказа?", variant="B0")
    assert text.audit["expanded"] and text.fragments and "vector" not in text.audit["channels"]
    vector = engine.run("orders", variant="B1")
    assert list(vector.audit["channels"]) == ["vector"] and vector.fragments
    assert "graph" not in engine.run("order", variant="B2").audit
    assert (
        engine.run("total", variant="B3").audit["ranked"]
        == engine.run("total", variant="B4").audit["ranked"]
    )
    assert not engine.run("zznonexistent").fragments
    assert engine.run("sumOfOrder", prefix="site", kind="typescript").fragments[0].path == "site.ts"

    class Down:
        def scores(self, *args):
            raise RuntimeError

    fallback = Retriever(corpus, None, Down()).run("total")
    assert fallback.warnings == ["VECTOR_UNAVAILABLE", "RERANKER_UNAVAILABLE"]
    assert fallback.fragments[0].symbol == "shop.cart.total"


def test_query_glossary_is_separate_from_semantic_search_and_visible_in_the_audit(
    corpus, monkeypatch
):
    engine = Retriever(corpus, FeatureEncoder())
    question = "Где рассчитывается итог заказа total?"
    assert engine.run(question, variant="B0").audit["expanded"]
    monkeypatch.setattr(corpus.db.settings, "encoder", "qwen")
    plain = engine.run(question, variant="B0").audit
    expanded = engine.run(question, variant="B0", expand=True).audit
    assert not plain["expanded"] and expanded["expanded"]
    assert "order" not in plain["terms"] and "order" in expanded["terms"]
    assert "total" in plain["terms"] and "total" in expanded["terms"]
    assert not engine.run("Where is total?", variant="B0", expand=True).audit["expanded"]
    assert not engine.run(question, variant="B1", expand=True).audit["expanded"]


def test_graph_paths_and_evidence(corpus):
    start = corpus.resolve("dispatch")[0]
    target = corpus.resolve("tax")[0]
    paths, truncated = trace_paths(corpus, start.id, target.id)
    assert len(paths) == 2 and not truncated
    assert all(len(p) == 2 and p[0].source == start.id and p[-1].target == target.id for p in paths)
    sub = walk(corpus, [start.id], "out", 2, ("calls",))
    assert len(sub.nodes) == 4 and len(sub.edges) == 5
    assert len([e for e in sub.edges if e.source == e.target]) == 1
    assert walk(corpus, [start.id], max_nodes=2).truncated
    graph = local_graph(corpus, start.id, "out", 2, ("calls",))
    edge = next(e for e in graph["edges"] if e["target"] != start.id and e["source"] == start.id)
    assert edge["site"]["start_line"] == 11 and edge["site"]["end_line"] == 12
    assert len(related_tests(corpus, target)) >= 1
    reverse = walk(corpus, [target.id], "in", 2, ("calls",))
    assert start.id in reverse.nodes and len(reverse.paths[start.id]) == 2


def test_overview_cache_and_sources(corpus):
    data = overview(corpus)
    assert len(data["modules"]) == 2 and data["route"]
    assert "order totals" in data["purpose"]["text"]
    assert any(p["entry_kind"] == "public_api" for p in data["entry_points"])
    assert data["graph"]["edges"][0]["count"] >= 1
    c = CorpusCache(corpus.db, corpus.store)
    first = c.load(corpus.snapshot, corpus.repo)
    assert c.load(corpus.snapshot, corpus.repo) is first
    c.evict(corpus.id)
    assert c.load(corpus.snapshot, corpus.repo) is not first
    assert first.read("src/shop/cart.py", 1, 1)["text"] == "def tax(order):"


def test_public_import_alias_follows_the_actual_reference(db):
    snap = seed(
        db,
        {
            "src/shop/__init__.py": "from .cart import total as quote\n",
            "src/shop/cart.py": "def total(): return 42\n",
            "src/shop/delivery.py": "def quote(): return 1\n",
        },
    )
    with db.transaction() as session:
        repo = session.get(Repository, snap.repo_id)
    corpus = Corpus(db, storage(db.settings), snap, repo)
    assert [s.qualname for s in corpus.resolve("shop.quote")] == ["shop.cart.total"]
    assert not corpus.resolve("shop.total")
