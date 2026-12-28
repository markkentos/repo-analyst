from __future__ import annotations

import re

from repomind.agent.cases import partitioned_checks
from repomind.agent.findings import Findings
from repomind.agent.observations import describe_use, handlers, test_checks
from repomind.analysis.linker import Edge
from repomind.analysis.parser import Symbol
from repomind.search.corpus import Data
from repomind.search.graph import IMPACT, walk
from repomind.search.lexicon import lexemes


def _handler_change(f: Findings) -> bool:
    """Find a registration and dynamic lookup on the same class or a known base."""
    if not re.search(
        r"(?i)(?:замен|поменя|смен|измен|replace|change).*?(?:обработчик|view|handler|endpoint|callback)",
        f.intent.question,
    ):
        return False
    c = f.c
    choices = []
    for key, refs in c.unknown.items():
        symbol = c.node(key)
        if symbol.kind != "method" or c.file(symbol.path).role != "implementation":
            continue
        if f.intent.selected and c.node(f.intent.selected).parent_id != symbol.parent_id:
            continue
        for ref in refs:
            if ref.reason != "dynamic_dispatch":
                continue
            lookup = re.search(r"\bself\.(\w+)\[([\w.]+)\]", ref.expression)
            if lookup and symbol.parent_id:
                choices.append((symbol, ref, lookup[1], lookup[2], symbol.parent_id))
    if len(choices) > 16:
        return False
    pairs = []
    for symbol, ref, table, selector, owner in choices:
        types = {owner}
        for _ in range(3):
            types |= {
                e.target
                for source in types
                for e in c.outgoing[source]
                if e.type == "inherits" and e.resolution == "resolved"
            }
        for parent in sorted(types):
            for member in c.outgoing[parent]:
                if member.type != "contains":
                    continue
                method = c.node(member.target)
                if method.kind != "method":
                    continue
                params = {p["name"] for p in method.meta.get("parameters", ())}
                for action in method.meta.get("actions", ()):
                    if action["kind"] != "assign":
                        continue
                    binding = re.fullmatch(
                        rf"self\.{re.escape(table)}\[[\w.]+\] = (\w+)", action["text"]
                    )
                    if binding and binding[1] in params:
                        pairs.append((symbol, ref, table, selector, method, action))
    if len(pairs) != 1:
        return False
    symbol, ref, table, selector, method, action = pairs[0]
    registration = f.book.add(
        c,
        method.path,
        max(method.start_line, action["line"] - 2),
        action["end"],
        purpose="registration",
    )
    site = f.book.from_location(c.site(ref), purpose="dynamic_lookup")
    if not registration or not site:
        return False
    f.selected = symbol.id
    ids = [registration, site]
    f.hint(f"{method.qualname}: {action['text']} | {symbol.qualname}: {ref.expression}", ids)
    f.add(
        f.say(
            f"При регистрации {method.name} сохраняет аргумент в {table}. В {symbol.name} выбор зависит от {selector}.",
            f"{method.name} registers its argument in {table}. In {symbol.name}, selection depends on {selector}.",
        ),
        ids,
    )
    f.add(
        f.say(
            "Если сохранить контракт аргументов и результата, может быть достаточно заменить функцию при регистрации в приложении. Необходимость менять сам механизм выбора из кода не следует.",
            "Keeping the argument and result contracts may let the application replace the registered function without changing the lookup mechanism.",
        ),
        ids,
        kind="inference",
    )
    f.limit(
        "Без кода конкретной регистрации в приложении нельзя перечислить все зависимые обработчики и тесты.",
        "The application's actual registrations are needed to identify all dependent handlers and tests.",
    )
    f.book.diagram([], roots=[method.id, symbol.id], unknown=[ref])
    return True


def read_tests(f: Findings, node: Symbol) -> list[Data]:
    """Find the enclosing test and its assertions, including calls inside fixtures or callbacks."""
    c = f.c
    related = f.tools.invoke("find_tests", node_id=node.id)["items"]
    matches: dict[str, tuple[int, Symbol]] = {}

    def include(owner: Symbol | None, bonus: int) -> None:
        while owner and owner.kind in {"function", "method"}:
            if owner.name.startswith("test_") or (
                owner.name.startswith("test") and owner.kind == "method"
            ):
                previous = matches.get(owner.id)
                if not previous or previous[0] < bonus:
                    matches[owner.id] = (bonus, owner)
                return
            owner = c.nodes.get(owner.parent_id or "")

    for row in related:
        include(c.node(row["id"]), 4 if row["reason"] == "direct" else 1)
    if f.tools.queries:
        for frag in f.tools.queries[0].fragments[:20]:
            if frag.role == "test" and node.name in frag.body:
                include(c.fragment_node(frag), 3)
    name = node.name.lower().strip("_")
    if len(name) > 2:
        for test in c.nodes.values():
            if test.name.startswith("test_") and c.file(test.path).role == "test":
                test_name = test.name.removeprefix("test_").lower()
                if test_name in {name, name + "s", name + "es"} or test_name.startswith(name + "_"):
                    include(test, 7 if test_name in {name, name + "s", name + "es"} else 4)
    terms = set(lexemes(name))

    def score(row: tuple[int, Symbol]) -> tuple[int, int, str, int]:
        priority, test = row
        words = set(lexemes(test.name))
        return -priority - 2 * len(terms & words), len(words - terms), test.path, test.start_line

    results = []
    for _, test in sorted(matches.values(), key=score)[:2]:
        if f.tools.empty_steps >= 2 or len(f.tools.trail) >= f.tools.maximum:
            break
        start = test.start_line
        end = min(test.end_line, start + 23)
        loc = f.tools.invoke(
            "read_source", file_id=c.file(test.path).id, start_line=start, end_line=end
        )
        results.append(
            {
                **c.definition(test),
                "site": c.location(test.path, start, end),
                "via": node.name,
                "reason": "candidate",
                "evidence_id": loc["evidence_id"],
            }
        )
    return results or related


def _use_context(f: Findings, source: Symbol, line: int, end: int) -> str | None:
    if source.kind in {"module", "file"}:
        return f.book.add(f.c, source.path, line, end, purpose="reexport")
    return f.book.add(
        f.c,
        source.path,
        source.start_line if line - source.start_line <= 16 else line - 7,
        min(source.end_line, end + 5),
        purpose="caller",
    )


def _call_note(f: Findings, edge: Edge, key: str) -> tuple[str, str]:
    """Return a grounded observation and the contract a caller may need to revisit."""
    actor = f.c.node(edge.source)
    record = f.book.records[key]
    detail = describe_use(actor, edge, record)
    if edge.type == "imports" and actor.path.rsplit("/", 1)[-1] == "__init__.py":
        return detail, f.say(
            "Импорт на уровне пакета может быть публичной точкой входа. Сверьте вызовы через пакет, даже если сам импорт не меняется.",
            "This package import may be a public re-export. Check consumers of the package API even if the import stays valid.",
        )
    if edge.type == "imports":
        return detail, f.say(
            "При переносе или переименовании проверьте путь импорта.",
            "A move or rename may require updating this import.",
        )
    if edge.type == "references":
        return detail, f.say(
            "Проверьте совместимость типа и значения, которые здесь читаются.",
            "Review the type and value expected by this read.",
        )
    if edge.type != "calls":
        return detail, f.say(
            f"Проверьте совместимость связи {edge.type}.",
            f"Check the {edge.type} dependency for compatibility.",
        )
    if re.search(r"исключени|ошиб|exception|error|raise", f.intent.question, re.I):
        branches = handlers(actor, edge, record)
        if branches:
            return detail + " · " + " · ".join(branches), f.say(
                "Если новый тип исключения не попадёт в эту ветку, ошибка может уйти вызывающему коду.",
                "If the new exception is outside this handler's scope, it may propagate to the caller.",
            )
        return detail, f.say(
            "Проверьте, где вызывающий код перехватывает ошибку.",
            "Check how callers handle the changed error.",
        )
    if re.search(r"return|result|output|возвращ|результат", f.intent.question, re.I):
        return detail, f.say(
            "Сверьте использование результата с новым типом или форматом.",
            "Check the expected return type and format.",
        )
    return detail, f.say(
        "При смене сигнатуры сверьте порядок и имена аргументов с новым объявлением.",
        "Check positional and named arguments against the changed signature.",
    )


def impact(f: Findings, node: Symbol) -> None:
    c = f.c
    if _handler_change(f):
        return
    f.tools.invoke("neighbors", node_id=node.id, direction="in", depth=2, types=list(IMPACT))
    tests = read_tests(f, node)
    graph = walk(c, [node.id], "in", 2, IMPACT)
    f.add(
        f.say(
            f"Точка изменения — {node.qualname} в {node.path}.",
            f"The change starts at {node.qualname} in {node.path}.",
        ),
        [f.book.definition(c, node)],
    )
    groups: dict[str, list[Data]] = {"direct": [], "transitive": [], "tests": [], "uncertain": []}
    labels = {
        "direct": f.say("Прямые обращения", "Direct uses"),
        "transitive": f.say("Косвенные зависимости", "Indirect dependencies"),
        "tests": f.say("Связанные тесты", "Related tests"),
        "uncertain": f.say("Возможные связи", "Possible links"),
    }
    for key, path in graph.paths.items():
        if not path:
            continue
        actor = c.node(key)
        group = "direct" if len(path) == 1 else "transitive"
        if any(edge.resolution == "candidate" for edge in path):
            group = "uncertain"
        if c.file(actor.path).role == "test":
            group = "tests"
        route = " → ".join([actor.qualname, *(c.node(e.target).qualname for e in reversed(path))])
        groups[group].append(
            {"node": key, "route": route, "edges": [edge.id for edge in reversed(path)]}
        )
        if len(groups[group]) > 3 or (group == "tests" and tests):
            continue
        edge = path[-1]
        detail = ""
        key_at_use = None
        if group in {"direct", "transitive"} and edge.type in {"calls", "references", "imports"}:
            key_at_use = _use_context(f, actor, edge.start_line, edge.end_line)
        reason = ""
        if key_at_use:
            detail, reason = _call_note(f, edge, key_at_use)
        if group == "tests":
            reason = f.say(
                "Проверьте ожидания теста и передаваемые аргументы.",
                "Review test inputs and expected results.",
            )
        elif group == "transitive":
            reason = f.say(
                "Изменение результата может повлиять на следующий уровень вызовов.",
                "A changed result may affect callers further up the chain.",
            )
        elif group == "uncertain":
            reason = f.say(
                "Возможна другая реализация при выполнении.",
                "A different implementation may be selected at runtime.",
            )
        elif not reason:
            reason = f.say(
                f"Проверьте совместимость связи {path[0].type}.",
                f"Check the {path[0].type} dependency for compatibility.",
            )
        ids = [f.site(item) for item in path[:-1]]
        ids.append(key_at_use or f.site(edge))
        if detail and len(detail) < 400:
            f.hint(f"{group} {route} | {detail}", ids)
            detail += ". "
        else:
            detail = ""
        priority = 0
        if group == "direct":
            if edge.guards or "except " in detail or actor.path.rsplit("/", 1)[-1] == "__init__.py":
                priority = 5
            elif edge.type == "calls":
                priority = 3
        elif group == "transitive":
            # Keep one path through a conditional caller even when many siblings share it.
            priority = 4 if path[0].guards and len(groups[group]) == 1 else 2
        f.add(
            f"{route}. {detail}{reason}",
            ids,
            group=labels[group],
            kind="inference",
            priority=priority,
        )
    if tests:
        for test in tests[:3]:
            anchor = f.book.from_location(test["site"])
            separate = partitioned_checks(c.node(test["id"]), test["site"])
            checks = (
                separate if separate and len(separate) <= 400 else " · ".join(test_checks(c, test))
            )
            example = f" {checks}." if checks else ""
            note = "Separate test cases" if separate else "Test"
            f.hint(f"{note} {test['label']} | {checks}", [anchor])
            f.add(
                f.say(
                    f"При изменении {node.name} проверьте ожидания {test['label']}.{example}",
                    f"Check the expectations in {test['label']} when changing {node.name}.{example}",
                ),
                [anchor],
                group=labels["tests"],
                kind="inference",
                priority=4 if checks else 0,
            )
    unknown = [
        ref
        for key in graph.nodes
        for ref in c.unknown.get(key, ())
        if ref.reason in {"dynamic_dispatch", "dynamic_lookup", "factory_or_expression"}
    ]
    f.book.diagram(
        graph.edges,
        roots=[node.id],
        unknown=unknown[:6],
        truncated=graph.truncated or len(unknown) > 6,
    )
    f.extra["impact"] = {"groups": groups, "test_count": len(tests), "unknown_count": len(unknown)}
    if not groups["direct"]:
        f.limit(
            "Прямых обращений в выбранной области не найдено.",
            "No direct uses were found in this scope.",
        )
    if graph.truncated:
        f.limit(
            "Показана часть зависимостей. Раскройте соседей интересующего узла.",
            "Only part of the dependency graph is shown. Expand a node to inspect more.",
        )
    f.limit(
        "За пределами снимка возможны другие потребители. Динамические цели и покрытие тестами требуют проверки при выполнении.",
        "External consumers may exist. Dynamic targets and test coverage need runtime verification.",
    )
