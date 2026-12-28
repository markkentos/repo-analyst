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


def test_branch_actions_and_short_circuit_guards():
    from repomind.analysis.conditions import guard_labels

    g = graph(
        {
            "routing.py": """\
def fallback(): pass
def forward(): pass
def dispatch(enabled, item):
    'if enabled: fallback()'
    if enabled and forward():
        return "ok"
    else:
        value = fallback()
    return value or forward()
def choose(tag):
    match tag:
        case "manual" if tag:
            return forward()
        case {"call": fallback}:
            return fallback()
"""
        }
    )
    guards = {e.start_line: guard_labels(e.guards) for e in g.edges if e.type == "calls"}
    assert guards == {
        5: ["enabled"],
        8: ["not (enabled and forward())"],
        9: ["not (value)"],
        13: ["case 'manual'", "tag"],
    }
    assert any(
        u.reason == "local_shadow" and u.start_line == 15 and u.expression == "fallback"
        for u in g.unresolved
    )
    dispatch = next(n for n in g.nodes.values() if n.name == "dispatch")
    actions = dispatch.meta["actions"]
    assert [(a["line"], a["kind"]) for a in actions] == [
        (6, "return"),
        (8, "assign"),
        (9, "return"),
    ]
    assert actions[1]["text"] == "value = fallback()"
    assert guard_labels(actions[1]["guards"]) == ["not (enabled and forward())"]


def test_context_managers_keep_acquisition_order_without_quoting_the_body():
    snippet = """\
async def stream(app, request):
    'with fake: yield None'
    yield None
    async with (
        app as a,
        request as r,
    ):
        yield r
    del a.tmp
    with closer():
        return
"""
    node = parse("core.py", snippet, len(snippet.splitlines())).symbols[-1]
    assert [(a["line"], a["end"], a["text"]) for a in node.meta["actions"]] == [
        (3, 3, "yield None"),
        (4, 6, "async with app as a, request as r"),
        (8, 8, "yield r"),
        (9, 9, "del a.tmp"),
        (10, 10, "with closer()"),
        (11, 11, "return"),
    ]


def test_control_metadata_is_bounded_and_keeps_scope():
    text = "def deep(a):\n" + "".join("    " * i + "if a:\n" for i in range(1, 7))
    text += "    " * 7 + "return a()\n"
    text += "def large():\n" + "    value = 2\n" * 150
    unit = parse("core.py", text, 159)
    deep, large = unit.symbols[2:]
    conditions = deep.meta["actions"][0]["guards"]
    assert len(conditions) == 4 and conditions[0]["outer_omitted"]
    assert len(large.meta["actions"]) == 128 and large.meta["actions_truncated"]
    assert not large.meta["actions"][0]["guards"]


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


def test_annotations_are_not_conflicting_runtime_definitions():
    source = """\
import typing as t
@t.overload
def transform(s: str) -> str: ...
@t.overload
def transform(s: int) -> int: ...
def transform(s): return s
def local(): return transform(1)
"""
    user = "from lib import transform as convert\ndef run(): return convert('a')"
    lib = parse("lib.py", source, 7)
    caller = parse("user.py", user, 2)
    old = [asdict(caller), asdict(lib)]
    g = Resolver([lib, caller], set()).link()
    defs = [n for n in g.nodes.values() if n.name == "transform"]
    assert len(defs) == 3 and [n.start_line for n in defs if n.meta.get("overload")] == [2, 4]
    assert [
        (g.nodes[e.source].name, g.nodes[e.target].start_line) for e in g.edges if e.type == "calls"
    ] == [("local", 6), ("run", 6)]
    assert [asdict(caller), asdict(lib)] == old
    # A later snapshot that drops the library must retain no cross-snapshot binding.
    orphan = Resolver([caller], set()).link()
    assert not any(e.type in {"calls", "imports"} for e in orphan.edges)
    assert not any(
        "target" in entry for n in orphan.nodes.values() for entry in n.meta.get("imports", [])
    )


def test_local_decorator_named_overload_does_not_hide_duplicates():
    g = graph(
        {"a.py": "def overload(x): return x\n@overload\ndef f(): pass\ndef f(): return 1\nf()"}
    )
    assert not any(n.meta.get("overload") for n in g.nodes.values())
    assert ("f", "ambiguous") in {(x.expression, x.reason) for x in g.unresolved}


def test_with_binding_is_candidate_only_when_enter_returns_receiver():
    source = """\
class Context:
    def __enter__(self):
        return self
    def send(self): return 1
class Other(Context):
    def __enter__(self):
        if flag: return external
        return self
def deliver():
    with Context() as s:
        s.send()
    with Other() as o:
        o.send()
"""
    g = graph({"x.py": source})
    assert ("x.deliver", "calls", "x.Context.send", 11, "candidate") in triples(g)
    assert any(
        u.expression == "o.send" and u.reason == "unknown_context_value" for u in g.unresolved
    )
    assert not any(e.type == "calls" and e.start_line == 13 for e in g.edges)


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


def test_annotation_can_propose_but_never_confirm_a_dynamic_target():
    g = graph(
        {
            "lib.py": "class Adapter:\n    def run(self): ...",
            "client.py": """\
from lib import Adapter as Backend
def typed(b: 'Backend'): return b.run()
def loose(b): return b.run()
def optional(b: Backend | None): return b.run()
def ref(b: Backend): return b.missing
""",
        }
    )
    assert ("client.typed", "calls", "lib.Adapter.run", 2, "candidate") in triples(g)
    assert any(e.method == "annotation.member" and e.start_line == 2 for e in g.edges)
    assert {u.start_line for u in g.unresolved} == {3, 4, 5}
    assert any(u.type == "references" and u.expression == "b.missing" for u in g.unresolved)


def test_deep_inheritance_and_repeated_diamonds_have_finite_resolution():
    rows = ["class Top:\n    def save(self): pass"]
    previous = "Top"
    for i in range(500):
        rows.extend(
            [
                f"class A{i}({previous}): pass",
                f"class B{i}({previous}): pass",
                f"class C{i}(A{i}, B{i}): pass",
            ]
        )
        previous = f"C{i}"
    rows.append(f"class Final({previous}):\n    def run(self): return self.save()")
    g = graph({"deep.py": "\n".join(rows)})
    assert any(e.type == "calls" and g.nodes[e.target].qualname == "deep.Top.save" for e in g.edges)
