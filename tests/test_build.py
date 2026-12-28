from __future__ import annotations

from itertools import pairwise

import numpy as np
import pytest

from repomind.analysis.chunks import chunk
from repomind.analysis.parser import parse
from repomind.config import Limits, Settings
from repomind.errors import Problem
from repomind.ingest.build import Builder, validate
from repomind.ingest.content import Entry, lines
from repomind.search.encoders import FeatureEncoder
from repomind.search.lexicon import lexemes, query_terms, tokens
from tests.fakes import documents


def entries(files):
    return [Entry(path, "file", len(text.encode()), text.encode) for path, text in files.items()]


def test_short_functions_docs_and_clipped_lines():
    doc = documents(
        {"src/lib.py": "class C:\n    @logged\n    def getUserById(self, id):\n        return id\n"}
    )[0]
    frags = chunk(doc, parse(doc.path, doc.text, doc.line_count))
    assert [(f.start_line, f.end_line) for f in frags] == [(1, 1), (2, 4)]
    assert "interface: getUserById" in frags[0].header
    assert "interface" not in frags[0].body
    assert "lib.C.getUserById" in frags[1].header
    assert (
        chunk(doc, parse(doc.path, doc.text, doc.line_count))[1].input_hash == frags[1].input_hash
    )
    md = documents({"docs/a.md": "# Top\n\n## A\nText\n## B\nMore\n"})[0]
    assert [f.symbol for f in chunk(md, None)] == ["Top", "Top / A", "Top / B"]
    giant = documents({"docs/a.txt": "hi " * 10000})[0]
    long = chunk(giant, None)
    assert len(long) == 1 and long[0].clipped and tokens(long[0].model_input) <= 800


def test_block_splitting_and_coverage():
    code = "def big():\n" + "".join(f"    do_work({i})\n" for i in range(520))
    doc = documents({"main.py": code})[0]
    pieces = chunk(doc, parse(doc.path, doc.text, doc.line_count))
    assert len(pieces) > 4 and len({f.node_id for f in pieces}) == 1
    assert max(tokens(f.model_input) for f in pieces) <= 800
    assert set(range(1, 522)) == {
        line for p in pieces for line in range(p.start_line, p.end_line + 1)
    }
    for a, b in pairwise(pieces):
        assert tokens("\n".join(lines(doc.text)[b.start_line - 1 : a.end_line])) <= 80


def test_names_and_feature_baseline():
    assert list(lexemes("getUserById")) == ["getuserbyid", "get", "user", "by", "id"]
    assert list(lexemes("HTTPClient")) == ["httpclient", "http", "client"]
    assert {"http_client", "http", "client"} <= set(lexemes("HTTP_client"))
    assert "headers" in query_terms("Где заголовки запроса?")
    enc = FeatureEncoder()
    a, b = enc.encode(["prepare_headers request headers", "sort_numbers values list"])
    q = enc.encode(["Где заголовки запроса?"], query=True)[0]
    assert q.shape == (1024,) and a @ q > b @ q and np.isclose(q @ q, 1.0)


def test_partial_and_no_fragments():
    result = Builder(Settings()).build(
        entries({"bad.py": "def invalid(", "good.py": "print(42)"}), ""
    )
    assert result.status == "partial" and result.coverage.text_only == 1
    assert result.coverage.report()["counts"] == {"PARSE_ERROR": 1}
    assert [*result.parsed] == ["good.py"]
    assert any(part.path == "bad.py" for part in result.fragments)
    with pytest.raises(Problem, match="NO_INDEXABLE_FILES"):
        Builder(Settings()).build(entries({"a.jpg": "not supported"}), "")


def test_reuse_keys_rename_deletion_and_fresh_build():
    original = {
        "app.py": "from lib import f\nf()\n",
        "lib.py": "def f(): return 1\n",
        "r.md": "# Docs\nWelcome!",
    }
    first = Builder(Settings()).build(entries(original), "")
    changed = {
        "app.py": original["app.py"],
        "renamed.py": original["lib.py"],
        "r.md": original["r.md"],
    }
    inc = Builder(
        Settings(),
        reuse_parsed=lambda docs: {"app.py": first.parsed["app.py"]},
        reuse_embeddings=lambda keys: {k: v for k, v in first.vectors.items() if k in keys},
    ).build(entries(changed), "")
    clean = Builder(Settings()).build(entries(changed), "")
    assert inc.graph == clean.graph and inc.fragments == clean.fragments
    assert inc.manifest["stages"]["embed"]["reused"] == 2
    assert first.fragments[1].body == inc.fragments[2].body
    assert first.fragments[1].input_hash != inc.fragments[2].input_hash
    assert not any(e.type == "calls" for e in inc.graph.edges)
    assert any(e.type == "calls" for e in first.graph.edges)
    assert Settings(index_revision="2").index_version != Settings().index_version
    assert Settings(encoder="qwen").index_version != Settings().index_version


def test_embedding_budget_and_channel_outage():
    class Down(FeatureEncoder):
        attempts = 0

        def encode(self, *args, **kwargs):
            self.attempts += 1
            raise RuntimeError("unavailable")

    down = Down()
    text = entries({"foo.md": "one two three"})
    with pytest.raises(Problem, match="IMPORT_LIMIT_EXCEEDED"):
        Builder(Settings(limits=Limits(corpus_tokens=1)), encoder=down).build(text, "")
    assert not down.attempts
    result = Builder(Settings(), encoder=down).build(text, "")
    assert result.status == "partial" and not result.vectors
    assert "vector" not in result.manifest["channels"]
    result.fragments[0].end_line = 2
    with pytest.raises(Problem, match="INDEX_INTEGRITY_ERROR"):
        validate(result.docs, result.graph, result.fragments, {})
