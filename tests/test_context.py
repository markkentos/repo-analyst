from __future__ import annotations

from repomind.agent.evidence import EvidenceBook
from repomind.agent.workflow import analyze
from repomind.search.retrieval import exact_symbols, name_weight
from tests.test_agent import retriever


def test_same_method_in_two_classes_is_disambiguated_with_a_fresh_citation(db):
    engine = retriever(
        db,
        {
            "m.py": """\
class Load:
    def select(self):
        return "input"

class Save:
    def select(self):
        return "output"
"""
        },
    )
    q = "Where is select?"
    options = analyze(engine, q).answer
    assert options["status"] == "needs_clarification" and not options["claims"]
    assert {row["label"] for row in options["choices"]} == {"m.Load.select", "m.Save.select"}
    chosen = next(row for row in options["choices"] if "Save" in row["label"])
    for out in (
        analyze(engine, q, selected=chosen["id"]),
        analyze(engine, "Where is Save.select?"),
    ):
        assert out.answer["status"] == "answered" and out.selected == chosen["id"]
        refs = {e["id"]: e for e in out.answer["evidence"]}
        for item in out.answer["claims"]:
            assert "input" not in item["text"] and "Load.select" not in item["text"]
            assert all(refs[key]["start_line"] >= 6 for key in item["evidence_ids"])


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


def test_trace_cites_a_distant_negative_guard_without_unrelated_lines(db):
    src = "def send(): pass\n\ndef route(flag):\n    if flag:\n        return 0\n    else:\n"
    src += "        unused = 123\n" * 45 + "        return send()\n"
    engine = retriever(db, {"router.py": src})
    c = engine.corpus
    result = analyze(engine, "Trace route() to send()", mode="trace")
    graph = result.answer["graph"]
    edge = next(e for e in graph["edges"] if e["expression"] == "send")
    refs = {e["id"]: e for e in result.answer["evidence"]}
    assert [(refs[k]["start_line"], refs[k]["end_line"]) for k in edge["evidence_ids"]] == [
        (52, 52),
        (4, 4),
    ]
    claim = next(row for row in result.answer["claims"] if " → " in row["text"])
    assert "not (flag)" in claim["text"]
    assert set(edge["evidence_ids"]) <= set(claim["evidence_ids"])
    assert graph["snapshot_id"] == c.id


def test_trace_links_preparations_and_the_returned_dynamic_result(db):
    engine = retriever(
        db,
        {
            "m.py": """\
def transform(writer, data):
    prepared = data.clean()
    return emit(writer, prepared)

def emit(writer, item):
    response = writer.output(item)
    return response
"""
        },
    )
    result = analyze(engine, "Trace transform to emit", mode="trace")
    answer = result.answer
    step = answer["claims"][0]
    assert (
        "prepared = data.clean()" in step["text"]
        and "return emit(writer, prepared)" in step["text"]
    )
    assert any(
        "response = writer.output(item)" in row["text"] and row["kind"] == "inference"
        for row in answer["claims"]
    )
    refs = {e["id"]: e for e in answer["evidence"]}
    assert any(refs[k]["start_line"] == 2 for k in step["evidence_ids"])
    assert any(row["expression"] == "writer.output" for row in answer["unresolved"])


def test_trace_exposes_caught_and_propagating_exceptions(db):
    engine = retriever(
        db,
        {
            "m.py": """\
def check(data):
    reason = None
    if data == 1:
        reason = "wrong"
    elif data == 2:
        reason = "empty"
    if reason:
        raise ValueError(reason)

def validate(value):
    try:
        check(value)
    except ValueError:
        return False
    return True
"""
        },
    )
    result = analyze(engine, "Trace validate to check", mode="trace")
    messages = [row["text"] for row in result.answer["claims"]]
    assert "except ValueError → return False" in messages[0]
    assert any(
        "data == 1" in msg and "data == 2" in msg and "raise ValueError" in msg for msg in messages
    )


def test_call_on_selected_receiver_is_separate_from_resolved_factory(db):
    engine = retriever(
        db,
        {
            "factory.py": """\
def select(config):
    return config["writer"]

def save(config, data):
    writer = select(config)
    with scope(data):
        with writer:
            return writer.save(data)
"""
        },
    )
    result = analyze(engine, "Trace save to select", mode="trace")
    answer = result.answer
    boundary = next(row for row in answer["claims"] if "writer.save(" in row["text"])
    assert boundary["kind"] == "inference"
    assert (
        "writer = select(config) → with scope(data) → with writer → return writer.save(data)"
        in boundary["text"]
    )
    refs = {e["id"]: e for e in answer["evidence"]}
    assert any(
        (refs[k]["start_line"], refs[k]["end_line"]) == (5, 8) for k in boundary["evidence_ids"]
    )
    assert all(e["expression"] != "writer.save" for e in answer["graph"]["edges"])


def test_conditional_reassignment_stops_receiver_backtracking(db):
    engine = retriever(
        db,
        {
            "factory.py": """\
def select(config):
    return config["writer"]

def save(config, data):
    writer = select(config)
    if data:
        writer = data
    return writer.store(data)
"""
        },
    )
    out = analyze(engine, "Trace save to select", mode="trace")
    boundary = next(row for row in out.answer["claims"] if "writer.store(" in row["text"])
    assert "select(config)" not in boundary["text"]


def test_consolidation_keeps_remote_and_cross_version_ranges_separate(db):
    target = retriever(db, {"m.py": "\n".join(f"a = {i}" for i in range(50))}).corpus
    base = retriever(db, {"m.py": "a = 1"}, "b" * 40).corpus
    book = EvidenceBook(target, base)
    start = book.add(target, "m.py", 1, 2)
    end = book.add(target, "m.py", 5, 7)
    far = book.add(target, "m.py", 50, 50)
    other = book.add(base, "m.py", 1, 1)
    joined = book.related_lines([end, start, far])
    assert len(joined) == 2 and joined[-1] == far
    assert book.records[joined[0]]["text"] == target.read("m.py", 1, 7)["text"]
    assert book.related_lines([start, other]) == [start, other]
    book.diagram_only.add(end)
    assert book.related_lines([start, end]) == [start, end]


def test_static_highlights_requested_assignment_with_both_conditions(db):
    source = """\
def write(output, err):
    # if err: output = fake
    if output is None:
        if err:
            output = stderr
        else:
            output = stdout
    if isinstance(output, bytes):
        binary_file = output
        if binary_file is not None:
            binary_file.flush()
            binary_file.write(output)
            binary_file.flush()
    return output
"""
    out = analyze(
        retriever(db, {"console.py": source}),
        "Where does write select standard error when a caller has not passed a file?",
    )
    claims = out.answer["claims"]
    answer = next(c for c in claims if "output = stderr" in c["text"])
    assert "output is None" in answer["text"] and " · err" in answer["text"]
    assert not any("fake" in c["text"] for c in claims)
    assert any("output = stdout" in c["text"] and "not (err)" in c["text"] for c in claims)
    refs = {e["id"]: e for e in out.answer["evidence"]}
    assert [(refs[k]["start_line"], refs[k]["end_line"]) for k in answer["evidence_ids"]] == [
        (3, 5)
    ]


def test_static_shows_conditional_early_return_and_opposite_branch(db):
    source = """\
def value(enabled):
    if enabled:
        return "ok"
    else:
        raise RuntimeError("offline")
"""
    out = analyze(retriever(db, {"settings.py": source}), "Где в value возникает RuntimeError?")
    assert any(
        "not (enabled)" in c["text"] and "RuntimeError" in c["text"] for c in out.answer["claims"]
    )
    assert any("return 'ok'" in c["text"] for c in out.answer["claims"])


def test_handler_question_reaches_only_one_unambiguous_table(db):
    from repomind.agent.trace import _handler_target

    source = """\
class Routes:
    def __call__(self):
        return self.main()
    def main(self):
        if self.debug:
            self.env["log"]()
        return self.middle()
    def middle(self):
        return self.deliver()
    def deliver(self):
        return self.table[self.name]()
    def other(self):
        return self.callbacks[self.name]()
    def either(self):
        return self.deliver() or self.other()
"""
    c = retriever(db, {"router.py": source}).corpus
    root = c.resolve("main")[0]
    question = "Как запрос доходит до обработчика маршрута?"
    assert _handler_target(c, root, question).name == "deliver"
    assert _handler_target(c, c.resolve("__call__")[0], question).name == "deliver"
    assert _handler_target(c, root, "What does main return?") == root
    both = c.resolve("either")[0]
    assert _handler_target(c, both, "Trace handler selection") == both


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
    assert "return Adapter()" in out.answer["claims"][0]["text"]


def test_architecture_tracks_conditional_default_and_attribute_use(db):
    engine = retriever(
        db,
        {
            "src/pkg/transport.py": "class Adapter: pass",
            "src/pkg/api.py": """\
from .transport import Adapter

class Client:
    backend: type = Adapter

    def connect(self):
        return self.backend()
""",
        },
    )
    out = analyze(engine, "Explain the Client architecture and transport")
    assert "backend: type = Adapter" in out.answer["claims"][0]["text"]
    use = out.answer["claims"][1]
    assert "connect" in use["text"] and "self.backend" in use["text"]
    assert use["kind"] == "inference"
    assert len(use["evidence_ids"]) == 2


def test_handler_impact_looks_for_a_registration_in_the_same_hierarchy(db):
    base = """\
class Registry:
    def register(self, key, fn):
        self.handlers[key] = fn

class Router(Registry):
    def deliver(self, name):
        return self.handlers[name]()
"""
    question = "What would change if I replace the handler in Router.deliver?"
    for i, body in enumerate((base, base.replace("Router(Registry)", "Router"))):
        engine = retriever(db, {"m.py": body}, str(i + 1) * 40)
        out = analyze(engine, question, mode="impact")
        message = out.answer["claims"][0]
        assert ("registers its argument in handlers" in message["text"]) == (i == 0)
        if not i:
            assert len(message["evidence_ids"]) == 2
            assert out.answer["unresolved"][0]["reason"] == "dynamic_dispatch"


def test_impact_cites_exception_handler_and_actual_test_expectation(db):
    engine = retriever(
        db,
        {
            "app.py": """\
def pay(item):
    raise ValueError(item)
def confirm(item):
    try:
        pay(item)
    except ValueError:
        return False
    return True
""",
            "tests/test_payment.py": """\
from app import pay
import pytest
def test_pay():
    with pytest.raises(ValueError):
        pay('x')
""",
        },
    )
    out = analyze(engine, "What will changing the exception in pay affect?", mode="impact")
    uses = out.answer["claims"]
    item = next(x for x in uses if "except ValueError" in x["text"])
    assert "return False" in item["text"]
    refs = {e["id"]: e for e in out.answer["evidence"]}
    assert any(refs[k]["end_line"] >= 7 for k in item["evidence_ids"])
    assert any("test_pay" in x["text"] and "raises(ValueError)" in x["text"] for x in uses)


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


def test_plan_keeps_positional_order_and_names_forwarded_keyword_risk(db):
    engine = retriever(
        db,
        {
            "stream.py": """\
def publish(events, sink, **options):
    for event in events:
        if event:
            sink.write(event, **options)
""",
            "tests/test_stream.py": """\
from stream import publish
def test_publish(sink):
    publish(['a'], sink)
    assert sink.data == ['a']
""",
        },
    )
    out = analyze(engine, "Propose adding optional parameter suffix to publish", mode="plan")
    answer = out.answer
    content = " ".join(row["text"] for row in answer["claims"])
    assert "events, sink" in content and "keyword-only parameter suffix" in content
    assert "sink.write(event, **options)" in content and "assert sink.data" in content
    assert any("arbitrary keyword" in item for item in answer["limitations"])
    assert all(len(item["evidence_ids"]) <= 16 for item in answer["claims"])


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


def test_property_read_and_dynamic_call_remain_distinct(db):
    engine = retriever(
        db,
        {
            "x.py": """\
class Cart:
    def __bool__(self):
        return self.available

    @property
    def available(self):
        return self.count() > 0

    def count(self):
        return 2
"""
        },
    )
    trace = analyze(engine, "Trace Cart.__bool__", mode="trace")
    graph = trace.answer["graph"]
    assert [(e["expression"], e["type"]) for e in graph["edges"]] == [
        ("self.available", "references"),
        ("self.count", "calls"),
    ]
    assert "Property access" in trace.answer["claims"][0]["text"]
    assert all(c["evidence_ids"] for c in trace.answer["claims"])


def test_trace_through_an_annotated_argument_is_conditional(db):
    engine = retriever(
        db,
        {
            "transport.py": """\
class Bus:
    def submit(self):
        return 1
def forward(bus: Bus):
    return bus.submit()
"""
        },
    )
    result = analyze(engine, "Trace forward", mode="trace")
    assert result.answer["graph"]["edges"][0]["resolution"] == "candidate"
    assert result.answer["claims"][0]["kind"] == "inference"


def test_unknown_runtime_facts_require_specific_evidence(db):
    engine = retriever(db, {"x.py": "def main(args): return args"})
    pairs = [
        ("С какими флагами запустили утилиту на нашем сервере?", "argv"),
        ("What proxy did my deployment use?", "proxy settings"),
        ("What terminal size was observed on my machine?", "redacted trace"),
        ("Какой тайм-аут на проде?", "timeout"),
    ]
    for q, marker in pairs:
        result = analyze(engine, q)
        assert result.answer["status"] == "insufficient_evidence"
        assert marker in result.answer["limitations"][0]
        assert not result.usage["generations"]
    assert analyze(engine, "How can I use main on my machine?").answer["status"] == "answered"


def test_independent_nested_decorators_do_not_create_a_call_between_factories(db):
    engine = retriever(
        db,
        {
            "decorators.py": """\
def mark(value):
    return value

def remember():
    def apply(fn):
        return mark(fn)
    return apply

def expose():
    def build(fn):
        return fn
    return build
"""
        },
    )
    result = analyze(
        engine, "Trace the remember decorator through the expose decorator", mode="trace"
    )
    graph = result.answer["graph"]
    assert [edge["expression"] for edge in graph["edges"] if edge["type"] == "calls"] == ["mark"]
    assert {node["label"] for node in graph["nodes"]} == {
        "decorators.remember",
        "decorators.remember.apply",
        "decorators.expose",
        "decorators.expose.build",
        "decorators.mark",
    }
