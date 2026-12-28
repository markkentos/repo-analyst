from __future__ import annotations

import re

from repomind.agent.findings import Findings
from repomind.analysis.parser import Symbol
from repomind.search.corpus import Data
from repomind.search.graph import IMPACT, walk
from repomind.search.lexicon import query_terms
from repomind.search.overview import overview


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


def impact(f: Findings, node: Symbol) -> None:
    c = f.c
    if _handler_change(f):
        return
    f.tools.invoke("neighbors", node_id=node.id, direction="in", depth=2, types=list(IMPACT))
    tests = f.tools.invoke("find_tests", node_id=node.id)["items"]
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
        if len(groups[group]) > 3:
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
        f.add(
            f"{route}. {reason}",
            [f.site(edge) for edge in path],
            group=labels[group],
            kind="inference",
        )
    if tests and not groups["tests"]:
        for test in tests[:3]:
            f.add(
                f.say(
                    f"Проверьте {test['label']} — в нём встречается {test['via']}.",
                    f"Inspect {test['label']}, which refers to {test['via']}.",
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


def plan(f: Findings, node: Symbol) -> None:
    c = f.c
    f.tools.invoke("neighbors", node_id=node.id, direction="in", depth=1, types=list(IMPACT))
    tests = f.tools.invoke("find_tests", node_id=node.id)["items"]
    goal = f.intent.question.strip()
    definition = f.cite(node)
    label = f"{node.qualname} ({node.path})"
    callers = [
        e
        for e in c.incoming.get(node.id, ())
        if e.type == "calls" and c.file(e.path).role == "implementation"
    ]
    contract = node.signature or node.qualname
    f.add(
        f.say(
            f"Начните с {label}. Текущий контракт — {contract}.",
            f"Start at {label}. The current contract is {contract}.",
        ),
        [definition],
        group=f.say("Точка расширения", "Integration point"),
    )
    parameter = re.search(
        r"(?:параметр\w*|parameter|argument|аргумент\w*)\s+[\x60'\"]?([a-zA-Z_]\w*)", goal, re.I
    )
    requested = (
        parameter[1] if parameter and parameter[1] not in {"to", "in", "for", "on"} else None
    )
    if re.search(r"параметр|аргумент|сигнатур|parameter|argument|signature", goal, re.I):
        name = f" {requested}" if requested else ""
        proposal = f.say(
            f"В {node.path} добавьте в {node.name} необязательный именованный параметр{name}. Значение по умолчанию должно сохранять прежний результат. Сравните результат вызова без параметра до и после изменения.",
            f"Add an optional keyword parameter{name} to {node.name} in {node.path}. Keep the previous behavior as the default. Compare calls without the parameter before and after the change.",
        )
    else:
        proposal = f.say(
            f"Зафиксируйте текущее поведение {node.name} тестом. Реализуйте требование «{goal[:220]}» в {node.path} отдельной веткой. Проверьте прежний и новый сценарии на одинаковом входе.",
            f"Capture current {node.name} behavior in a test. Implement “{goal[:220]}” in a separate branch in {node.path}. Compare the old and new scenarios on the same input.",
        )
    f.add(proposal, [definition], kind="proposal", group=f.say("1. Изменение", "1. Change"))
    if callers:
        sites = ", ".join(f"{e.path} · {c.node(e.source).name}" for e in callers[:3])
        f.add(
            f.say(
                f"Проверьте вызывающий код — {sites}. Передавайте новые данные только в нужных сценариях. Убедитесь, что существующие вызовы сохраняют результат.",
                f"Review callers in {sites}. Pass new data only where needed. Confirm that existing calls keep their results.",
            ),
            [f.site(e) for e in callers[:3]],
            kind="proposal",
            group=f.say("2. Интеграция", "2. Integration"),
        )
    else:
        f.add(
            f.say(
                "Зафиксируйте публичный контракт в документации. Проверьте совместимость со старым примером вызова.",
                "Document the public contract and verify compatibility with an old usage example.",
            ),
            [definition],
            kind="proposal",
            group=f.say("2. Совместимость", "2. Compatibility"),
        )
    if tests:
        selected = tests[0]
        anchor = f.book.from_location(selected["site"])
        where = f"{selected['path']} ({selected['label']})"
    else:
        where = f"tests/test_{node.path.rsplit('/', 1)[-1].split('.')[0]}_change.py"
        where += f.say(" (предлагаемый новый файл)", " (proposed new file)")
        anchor = None
    f.add(
        f.say(
            f"В {where} добавьте три проверки — прежнее поведение, новый вариант и некорректный ввод. Новый тест должен выявлять отсутствие доработки на исходной версии и проходить после неё.",
            f"In {where}, cover legacy behavior, the new case and invalid input. Verify that the new case fails before implementation and passes afterward.",
        ),
        [definition, anchor],
        kind="proposal",
        group=f.say("3. Проверка", "3. Verification"),
    )
    f.add(
        f.say(
            "Предполагается обратная совместимость. Если менять поведение по умолчанию, сначала объявите переходный период для внешних пользователей.",
            "This assumes backward compatibility. A change to the default requires a migration period for external callers.",
        ),
        [definition],
        kind="proposal",
        group=f.say("Риски и допущения", "Risks and assumptions"),
    )
    f.extra["goal"] = goal
    f.limit(
        "План предложен для выбранной версии. Файлы не изменялись, тесты правки не запускались.",
        "This plan targets the selected version. No files were modified or tests of the proposed change executed.",
    )
    if callers:
        f.book.diagram(callers[:4], roots=[node.id], truncated=len(callers) > 4)


def architecture(f: Findings) -> None:
    c = f.c
    data = overview(c)
    if description := data["purpose"]:
        f.add(
            f.say("Описание проекта в документации", "Project description from the documentation")
            + " — "
            + description["text"],
            [f.book.from_location(description)],
        )
    modules = data["modules"]
    if modules:
        f.add(
            f.say(
                "Основные модули по числу статических связей",
                "Central modules by static references",
            )
            + " — "
            + ", ".join(m["label"] for m in modules)
            + ".",
            [f.book.from_location(m) for m in modules],
        )
    for point in data["entry_points"][:3]:
        f.add(
            f.say(
                f"Точка входа — {point['label']} в {point['path']}.",
                f"Entry point — {point['label']} in {point['path']}.",
            ),
            [f.book.from_location(point)],
        )
    edges = []
    for group in data["graph"]["edges"][:6]:
        edge = next((e for rows in c.outgoing.values() for e in rows if e.id == group["id"]), None)
        if edge:
            edges.append(edge)
            if len(edges) <= 2:
                f.add(
                    f"{c.node(edge.source).qualname} → {c.node(edge.target).qualname} ({edge.type}).",
                    [f.site(edge)],
                )
    if edges:
        f.book.diagram(edges)


def _change_score(change: Data, words: set[str]) -> tuple[int, bool, bool, str]:
    names = " ".join(sym["name"] for sym in change["symbols"])
    value = " ".join(
        [
            change["path"],
            names,
            *[line["text"] for line in change["lines"] if line["type"] != "context"],
        ]
    ).lower()
    return (
        -sum(1 for word in words if word in value),
        change["category"] not in {"compatibility", "implementation"},
        change["category"] != "compatibility",
        change["path"],
    )


def differences(f: Findings) -> None:
    f.tools.invoke("get_diff")
    comparison = f.tools.comparison
    assert comparison is not None
    f.extra["comparison"] = comparison.summary
    if not comparison.changes:
        if comparison.summary["common_scope"] is None:
            f.limit(
                "Области не пересекаются. Импортируйте один и тот же каталог в обеих версиях.",
                "The scopes do not overlap. Import the same directory on both sides.",
                partial=True,
            )
        return
    words = set(query_terms(f.intent.question))
    ordered = sorted(comparison.changes, key=lambda change: _change_score(change, words))
    labels = {
        "added": ("Добавлен", "Added"),
        "deleted": ("Удалён", "Deleted"),
        "modified": ("Изменён", "Modified"),
        "moved": ("Возможно перемещён", "Possibly moved"),
        "renamed": ("Возможно переименован", "Possibly renamed"),
    }
    categories = {
        "implementation": f.say("Реализация", "Implementation"),
        "compatibility": f.say("Риск несовместимости", "Compatibility risk"),
        "test": f.say("Тесты", "Tests"),
        "documentation": f.say("Документация", "Documentation"),
        "example": f.say("Примеры", "Examples"),
        "configuration": f.say("Конфигурация", "Configuration"),
    }
    for item in ordered[:6]:
        if item["status"] == "unverified":
            continue
        status = f.say(*labels[item["status"]])
        path = item["path"]
        if item["old_path"] and item["old_path"] != path:
            path = item["old_path"] + " → " + path
        ids = [
            f.book.from_location(item[side], purpose="change")
            for side in ("base", "target")
            if item[side]
        ]
        f.add(
            f"{status} {path}.",
            ids,
            group=categories[item["category"]],
            kind="inference" if item["hypothesis"] else "fact",
        )
        for symbol in sorted(
            item["symbols"],
            key=lambda s: (-sum(w in s["name"].lower() for w in words), s["kind"] == "class"),
        )[:2]:
            a, b = symbol["base"], symbol["target"]
            if a and b and "signature" in symbol["changed_fields"]:
                text = f"{a['signature']} → {b['signature']}."
            elif a and b and "raises" in symbol["changed_fields"]:
                text = f.say(
                    f"В {symbol['name']} изменились явные исключения.",
                    f"Explicit raises changed in {symbol['name']}.",
                )
            elif a and b:
                continue
            else:
                text = f"{f.say(*labels[symbol['status']])} {symbol['name']}."
            f.add(
                text,
                [f.book.from_location(x, purpose="change") for x in (a, b) if x],
                group=categories[item["category"]],
            )
    if comparison.summary["limitations"]:
        f.limit(
            "Сравнение ограничено общим охватом двух индексов. Причины указаны в изменениях.",
            "The comparison covers only the common indexed scope. See the change report for details.",
            partial=True,
        )
    if comparison.summary["categories"].get("compatibility"):
        f.limit(
            "Для оценки совместимости с конкретным клиентом нужен его вызывающий код.",
            "Assessing client compatibility requires the client's call sites.",
        )
