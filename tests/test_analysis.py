from __future__ import annotations

from dataclasses import asdict

import pytest

from repomind.analysis.isolation import isolated_parse
from repomind.analysis.linker import Graph, Resolver
from repomind.analysis.parser import Parsed, parse
from repomind.config import Limits
from tests.fakes import documents

APP = """\
from .base import Base as Parent
from .util import work as perform
import external

def wrap(f):
    return f

class A(Parent):
    @wrap
    async def run(self, handler):
        def вложенная():
            return perform()
        if handler:
            return handler()
        self.save()
        return вложенная()

class B:
    def run(self):
        return 2

def call(perform):
    return perform()

def repeat(): pass
def repeat(): pass
def loose(name):
    repeat()
    external.start()
    return handlers[name]()
"""
BASE = """\
from . import util

class Base:
    def save(self):
        return util.work()

    def process(self):
        self.save()
"""
SOURCES = {
    "src/pkg/__init__.py": "from .app import A as Public\n",
    "src/pkg/app.py": APP.replace("\n", "\r\n"),
    "src/pkg/base.py": BASE,
    "src/pkg/util.py": "from . import base\ndef work(): return 42\n",
    "tests/test_work.py": "from pkg.util import work\ndef test_it(): assert work() == 42\n",
}


def graph(sources: dict[str, str]) -> Graph:
    docs = documents(sources)
    units = [parse(doc.path, doc.text, doc.line_count) for doc in docs]
    return Resolver(units, {doc.path for doc in docs if doc.role == "test"}).link()


def triples(g: Graph):
    return {
        (g.nodes[e.source].qualname, e.type, g.nodes[e.target].qualname, e.start_line, e.resolution)
        for e in g.edges
    }


def test_definitions_and_exact_coordinates():
    g = graph(SOURCES)
    methods = [(n.qualname, n.start_line, n.end_line) for n in g.nodes.values() if n.name == "run"]
    assert methods == [("pkg.app.A.run", 9, 16), ("pkg.app.B.run", 19, 20)]
    run = next(n for n in g.nodes.values() if n.qualname == "pkg.app.A.run")
    assert run.signature == "async def run(self, handler)" and run.meta["async"]
    assert run.meta["def_line"] == 10 and run.decorators == ["wrap"]
    repeated = [(n.id, n.start_line) for n in g.nodes.values() if n.name == "repeat"]
    assert len({k for k, _ in repeated}) == 2 and [line for _, line in repeated] == [25, 26]
    assert set(g.nodes) == set(graph(dict(reversed(list(SOURCES.items())))).nodes)


def test_scopes_aliases_cycles_tests_and_dynamic_boundary():
    g = graph(SOURCES)
    assert {
        ("pkg.app", "imports", "pkg.base.Base", 1, "resolved"),
        ("pkg.app.A", "inherits", "pkg.base.Base", 8, "resolved"),
        ("pkg.app.A.run", "decorated_by", "pkg.app.wrap", 9, "resolved"),
        ("pkg.app.A.run", "calls", "pkg.base.Base.save", 15, "resolved"),
        ("pkg.app.A.run", "calls", "pkg.app.A.run.вложенная", 16, "resolved"),
        ("pkg.app.A.run.вложенная", "calls", "pkg.util.work", 12, "resolved"),
        ("pkg.base", "imports", "pkg.util", 1, "resolved"),
        ("pkg.util", "imports", "pkg.base", 1, "resolved"),
        ("tests.test_work.test_it", "tests", "pkg.util.work", 2, "resolved"),
    } <= triples(g)
    unknown = {(u.expression, u.start_line, u.reason) for u in g.unresolved}
    assert {
        ("handler", 14, "parameter"),
        ("perform", 23, "parameter"),
        ("repeat", 28, "ambiguous"),
        ("handlers[name]", 30, "dynamic_dispatch"),
        ("external.start", 29, "unknown_receiver"),
    } <= unknown
    assert not any(e.type == "calls" and e.start_line in {14, 23, 28, 30} for e in g.edges)
    control = next(u for u in g.unresolved if u.expression == "handler").guards
    assert control == [{"kind": "if", "line": 13, "end": 13, "text": "handler"}]


def test_overrides_and_constructor_inference_are_candidates():
    g = graph(
        {
            **SOURCES,
            "client.py": """\
from pkg import Public
from pkg.base import Base
class Child(Base):
    def save(self): return super().save()
def send():
    obj = Public()
    return obj.run(None)
""",
        }
    )
    assert {
        ("pkg.base.Base.process", "calls", "pkg.base.Base.save", 8, "candidate"),
        ("client.Child.save", "calls", "pkg.base.Base.save", 4, "resolved"),
        ("client.send", "calls", "pkg.app.A", 6, "resolved"),
        ("client.send", "calls", "pkg.app.A.run", 7, "candidate"),
    } <= triples(g)


def test_stub_does_not_replace_implementation():
    g = graph(
        {
            "a.py": "def f(): return 2",
            "a.pyi": "def f() -> int: ...",
            "b.py": "from a import f\nf()",
        }
    )
    call = next(e for e in g.edges if e.type == "calls")
    assert g.nodes[call.target].path == "a.py"


@pytest.mark.parametrize(
    "source",
    [
        "from a import f\ndef call():\n    return [f() for f in items]",
        "from a import f\ndef call():\n    return lambda f: f()",
        "from a import f\ndef call():\n    f = get_callable()\n    return f()",
    ],
)
def test_local_names_never_resolve_to_unrelated_function(source):
    g = graph({"a.py": "def f(): return 1", "b.py": source})
    assert not any(e.type == "calls" and g.nodes[e.target].name == "f" for e in g.edges)


def test_parse_isolation_and_syntax_fallback(tmp_path):
    output = tmp_path / "unexpected"
    doc, bad = documents(
        {
            "a.py": f"open({str(output)!r},'w')\n" + APP.replace("from .base", "from base"),
            "b.py": "def missing(",
        }
    )
    parsed = isolated_parse(doc, Limits())
    assert isinstance(parsed, Parsed)
    assert Parsed.load(asdict(parsed)) == parse(doc.path, doc.text, doc.line_count)
    assert not output.exists()
    assert isolated_parse(bad, Limits()) == "PARSE_ERROR"
