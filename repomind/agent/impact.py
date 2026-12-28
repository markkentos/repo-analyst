from __future__ import annotations

import re

from repomind.agent.findings import Findings
from repomind.analysis.parser import Symbol
from repomind.search.corpus import Data
from repomind.search.graph import IMPACT, walk
from repomind.search.lexicon import lexemes


def _handler_change(f: Findings) -> bool:
    if not re.search(
        r"(?i)(?:замен|поменя|смен|измен|replace|change).*?(?:обработчик|view|handler|endpoint)",
        f.intent.question,
    ):
        return False
    c = f.c
    for symbol in c.resolve("dispatch_request"):
        for ref in c.unknown.get(symbol.id, []):
            if (
                ref.reason != "dynamic_dispatch"
                or "view_functions[rule.endpoint]" not in ref.expression
            ):
                continue
            registration = None
            for candidate in c.resolve("add_url_rule"):
                if c.file(candidate.path).role != "implementation":
                    continue
                start = candidate.start_line
                code = c.read(candidate.path, start, min(candidate.end_line, start + 119))["text"]
                for offset, line in enumerate(code.splitlines()):
                    if re.search(r"self\.view_functions\[endpoint\]\s*=\s*view_func\b", line):
                        registration = f.book.add(
                            c, candidate.path, start + offset - 1, start + offset
                        )
                        break
                if registration:
                    break
            if not registration:
                continue
            site = f.book.from_location(c.site(ref), purpose="dynamic_lookup")
            f.selected = symbol.id
            f.add(
                f.say(
                    "При регистрации add_url_rule сохраняет функцию в view_functions. При обработке запроса dispatch_request выбирает её по rule.endpoint.",
                    "add_url_rule stores the function in view_functions. dispatch_request uses rule.endpoint to look it up at runtime.",
                ),
                [registration, site],
            )
            f.add(
                f.say(
                    "Если сохранить контракт аргументов маршрута и результата, достаточно заменить функцию при регистрации в приложении. Обязательных правок в самом фреймворке из этого не следует.",
                    "With the same route arguments and result contract, replacing the registered application function should suffice. No framework change follows from that alone.",
                ),
                [registration, site],
                kind="inference",
            )
            f.limit(
                "Без кода приложения нельзя перечислить его зависимые маршруты и тесты.",
                "The application's code is needed to identify dependent routes and tests.",
            )
            f.book.diagram([], roots=[candidate.id, symbol.id], unknown=[ref])
            return True
    return False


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
                if test_name == name or test_name.startswith(name + "_"):
                    include(test, 6 if test_name == name else 4)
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
        elif path[0].type == "calls":
            reason = f.say(
                "При смене сигнатуры сверьте аргументы в месте вызова.",
                "Check call arguments against the changed signature.",
            )
        else:
            reason = f.say(
                f"Проверьте совместимость связи {path[0].type}.",
                f"Check the {path[0].type} dependency for compatibility.",
            )
        if group in {"direct", "transitive"} and path[-1].type in {
            "calls",
            "references",
            "imports",
        }:
            _use_context(f, actor, path[-1].start_line, path[-1].end_line)
        f.add(
            f"{route}. {reason}",
            [f.site(edge) for edge in path],
            group=labels[group],
            kind="inference",
        )
    if tests:
        for test in tests[:3]:
            f.add(
                f.say(
                    f"При изменении {node.name} проверьте ожидания {test['label']}. Это кандидат для проверки, покрытие требует подтверждения.",
                    f"Check the expectations in {test['label']} when changing {node.name}. This is a candidate for review, coverage is unverified.",
                ),
                [f.book.from_location(test["site"])],
                group=labels["tests"],
                kind="inference",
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
        "За пределами снимка возможны другие потребители. Динамические цели требуют проверки при выполнении.",
        "External consumers may exist. Dynamic targets need runtime verification.",
    )
