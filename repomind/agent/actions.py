from __future__ import annotations

import re

from repomind.agent.findings import Findings
from repomind.agent.statements import source_order
from repomind.agent.structure import boundaries
from repomind.analysis.parser import Symbol
from repomind.search.corpus import Corpus, Data
from repomind.search.graph import IMPACT, walk
from repomind.search.lexicon import lexemes, query_terms
from repomind.search.overview import overview
from repomind.search.retrieval import IDENTIFIER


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


def _read_tests(f: Findings, node: Symbol) -> list[Data]:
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
    tests = _read_tests(f, node)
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


def plan(f: Findings, node: Symbol) -> None:
    c = f.c
    f.tools.invoke("neighbors", node_id=node.id, direction="in", depth=1, types=list(IMPACT))
    tests = _read_tests(f, node)
    goal = f.intent.question.strip()
    definition = f.cite(node, end=node.start_line + 99)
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
    if boundaries(f):
        return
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


def _named_change(change: Data, names: set[str]) -> Data | None:
    """Prefer a requested member to its entire class or another edit in the same file."""
    for symbol in sorted(change["symbols"], key=lambda s: (s["kind"] == "class", -len(s["name"]))):
        if any(
            symbol["name"] == name
            or symbol["name"].endswith("." + name)
            or name.endswith("." + symbol["name"])
            for name in names
        ):
            return dict(symbol)
    return None


def _change_context(
    c: Corpus, change: Data, side: str, focus: Data | None, words: set[str]
) -> Data | None:
    """Use corresponding context lines for an insertion or deletion on the opposite side."""
    record = change[side]
    if not record:
        return None
    path = record["path"]
    length = c.file(path).line_count
    if not length:
        return None
    member = focus and focus[side]
    lo = member["start_line"] if member else 1
    hi = member["symbol_end"] if member else length
    selected = [
        (line[side + "_line"], line)
        for line in change["lines"]
        if line[side + "_line"] and lo <= line[side + "_line"] <= hi
    ]
    if member and not words.intersection({"docs", "docstring", "documentation", "документация"}):
        symbol = c.node(member["id"])
        statements = symbol.meta.get("blocks", [])
        if change["truncated"]:
            # The file-level preview may end before the requested symbol starts.
            # The per-symbol comparison still has both independent source locations.
            first = statements[1] if symbol.doc and len(statements) > 1 else lo
            if hi - first < 48:
                return c.location(path, first, hi)
            if not any(n >= first for n, _ in selected):
                return c.location(path, first, min(hi, first + 47))
        if symbol.doc and len(statements) > 1:
            code = [(n, line) for n, line in selected if n >= statements[1]]
            if code and not (
                {"signature", "parameters", "decorators"}
                & set(focus["changed_fields"] if focus else [])
            ):
                selected = code
    if not selected:
        if member:
            return c.location(path, lo, min(hi, lo + 24))
        return c.location(
            path, record["start_line"], min(record["end_line"], record["start_line"] + 12)
        )
    center, max_score = selected[0][0], -1
    for n, line in selected:
        score = len(words.intersection(lexemes(line["text"]))) * 2 + int(line["type"] != "context")
        if score > max_score:
            center, max_score = n, score
    margin = 6 if member else 1
    radius = 24 if member else 6
    start = max(lo, selected[0][0] - margin, center - radius)
    end = min(hi, selected[-1][0] + margin, center + radius)
    return c.location(path, start, end)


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
    names = set(IDENTIFIER.findall(f.intent.question))
    matching = [(ch, focus) for ch in comparison.changes if (focus := _named_change(ch, names))]
    ordered = sorted(comparison.changes, key=lambda change: _change_score(change, words))
    base = f.book.base
    assert base is not None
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
    preview: list[tuple[Data, Data | None]] = []
    if matching:
        preview.extend(sorted(matching, key=lambda pair: _change_score(pair[0], words))[:2])
    else:
        preview.extend((ch, None) for ch in ordered[:4])
    for item, focus in preview:
        if item["status"] == "unverified":
            continue
        status = f.say(*labels[item["status"]])
        path = item["path"]
        if item["old_path"] and item["old_path"] != path:
            path = item["old_path"] + " → " + path
        ids = []
        orders: list[tuple[str, str, str]] = []
        for side, source in (("base", base), ("target", f.c)):
            loc = _change_context(source, item, side, focus, words)
            if loc:
                key = f.book.from_location(loc, purpose="change")
                ids.append(key)
                if key and focus and focus[side] and item["status"] == "modified":
                    edited = {
                        ln[side + "_line"]
                        for ln in item["lines"]
                        if ln["type"] != "context"
                        and ln[side + "_line"]
                        and loc["start_line"] <= ln[side + "_line"] <= loc["end_line"]
                    }
                    steps = source_order(source, loc, edited, words)
                    if steps:
                        owner, sequence = steps
                        summary = " → ".join(sequence)
                        f.hint(f"{side} {owner} in source order: {summary}", [key])
                        orders.append((side, f"{owner} — {summary}", key))
        f.add(
            f"{status} {path}.",
            ids,
            group=categories[item["category"]],
            kind="inference" if item["hypothesis"] else "fact",
        )
        if len(orders) == 2 and orders[0][1] != orders[1][1]:
            for side, sequence_text, key in orders:
                group = f.say("Было", "Base") if side == "base" else f.say("Стало", "Target")
                f.add(
                    f.say(
                        f"Порядок фрагментов в {sequence_text}.",
                        f"Source order in {sequence_text}.",
                    ),
                    [key],
                    group=group,
                )
        for symbol in sorted(
            [focus] if focus else item["symbols"],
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
                if not focus or (len(orders) == 2 and orders[0][1] != orders[1][1]):
                    continue
                text = f.say(
                    f"В {symbol['name']} изменилось тело определения. Сравните отмеченные участки до и после правки.",
                    f"The body of {symbol['name']} changed. Compare the marked sections before and after the edit.",
                )
                f.add(text, ids, group=categories[item["category"]])
                continue
            else:
                text = f"{f.say(*labels[symbol['status']])} {symbol['name']}."
            f.add(
                text,
                [f.book.from_location(x, purpose="change") for x in (a, b) if x],
                group=categories[item["category"]],
            )
    if len(comparison.changes) > len(preview):
        f.limit(
            f"В кратком ответе выбрано файлов — {len(preview)} из {len(comparison.changes)}. Полный список доступен в изменениях.",
            f"The summary selects {len(preview)} of {len(comparison.changes)} files. See Changes for the full list.",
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
