from __future__ import annotations

import re
from collections import deque

from repomind.agent.findings import Findings
from repomind.analysis.linker import Edge
from repomind.analysis.parser import Symbol
from repomind.search.corpus import Corpus
from repomind.search.graph import trace_paths
from repomind.search.lexicon import query_terms


def _entry(c: Corpus, center: Symbol) -> Symbol:
    """Find an implementation entry leading to the requested behavior, not a test caller."""
    seen = {center.id}
    queue = deque([(center, 0)])
    candidates = []
    while queue and len(seen) < 250:
        node, depth = queue.popleft()
        if depth >= 6:
            continue
        for edge in c.incoming.get(node.id, ()):
            if (
                edge.type != "calls"
                or edge.source in seen
                or c.file(edge.path).role != "implementation"
            ):
                continue
            source = c.node(edge.source)
            seen.add(source.id)
            rank = (
                6
                if source.name in {"__call__", "main", "cli"} or source.meta.get("executable")
                else 4
                if not source.name.startswith("_")
                else 2
            )
            if center.parent_id == source.parent_id:
                rank += 1
            candidates.append((rank, depth, source))
            queue.append((source, depth + 1))
    return max(candidates, key=lambda row: (row[0], row[1]), default=(0, 0, center))[2]


def _chain(c: Corpus, center: Symbol, question: str) -> list[Edge]:
    entry = _entry(c, center)
    words = set(re.findall(r"\w+", question))
    named = sorted(
        (
            s
            for s in c.nodes.values()
            if s.kind in {"function", "method"}
            and s.name in words
            and c.file(s.path).role == "implementation"
        ),
        key=lambda n: question.find(n.name),
    )
    if len(named) >= 2:
        for first in named[:3]:
            for last in reversed(named[-3:]):
                if first.id != last.id and (paths := trace_paths(c, first.id, last.id)[0]):
                    return paths[0]
    if entry.id != center.id:
        paths, _ = trace_paths(c, entry.id, center.id)
        if paths:
            return paths[0]
    terms = set(query_terms(question))
    visited = {center.id}
    path: list[Edge] = []
    node = center
    while len(path) < 6:
        edges = [
            e for e in c.outgoing.get(node.id, ()) if e.type == "calls" and e.target not in visited
        ]
        if not edges:
            break

        def weight(e: Edge) -> tuple[int, bool, int]:
            target = c.node(e.target)
            return (
                len(terms.intersection(target.name.split("_"))),
                e.resolution == "resolved",
                sum(edge.type == "calls" for edge in c.outgoing.get(target.id, ())),
            )

        edge = max(edges, key=weight)
        path.append(edge)
        node = c.node(edge.target)
        visited.add(node.id)
    return path


def _call(c: Corpus, owner: Symbol, name: str) -> Edge | None:
    return next(
        (e for e in c.outgoing[owner.id] if e.type == "calls" and c.node(e.target).name == name),
        None,
    )


def _route_dispatch(f: Findings, node: Symbol, path: list[Edge]) -> bool:
    """Recognize the WSGI dispatcher idiom only when calls, guards and lookup agree."""
    c = f.c
    dynamic = next(
        (
            ref
            for ref in c.unknown.get(node.id, ())
            if ref.reason == "dynamic_dispatch"
            and "view_functions[rule.endpoint]" in ref.expression
        ),
        None,
    )
    if not dynamic or not path or path[-1].target != node.id:
        return False
    dispatch = path[-1]
    coordinator = c.node(dispatch.source)
    pre = _call(c, coordinator, "preprocess_request")
    final = _call(c, coordinator, "finalize_request")
    auto = _call(c, node, "make_default_options_response")
    routing = _call(c, node, "raise_routing_exception")
    if not (pre and final and auto and routing and node.parent_id):
        return False
    app_class = c.node(node.parent_id).name
    if node.name != "dispatch_request" or coordinator.name != "full_dispatch_request":
        return False
    if not (
        pre.start_line < dispatch.start_line < final.start_line
        and routing.start_line < auto.start_line < dynamic.start_line
    ):
        return False
    if not any(g["text"] == "rv is None" and g["kind"] == "if" for g in dispatch.guards):
        return False
    if not any(
        "OPTIONS" in g["text"] and "provide_automatic_options" in g["text"] for g in auto.guards
    ):
        return False
    hook = c.node(pre.target)
    early = next(
        (
            ctrl
            for ctrl in hook.meta.get("control", [])
            if ctrl["kind"] == "if" and ctrl["text"] == "rv is not None"
        ),
        None,
    )
    if not early:
        return False
    site = f.book.add(
        c,
        coordinator.path,
        max(coordinator.start_line, pre.start_line - 2),
        final.end_line,
        purpose="guard",
    )
    early_id = f.book.add(
        c,
        hook.path,
        max(hook.start_line, early["line"] - 5),
        min(hook.end_line, early["line"] + 3),
        purpose="early_return",
    )
    branches = f.book.add(
        c,
        node.path,
        max(node.start_line, routing.start_line - 2),
        min(node.end_line, auto.end_line + 1),
        purpose="branches",
    )
    lookup = f.book.add(
        c,
        node.path,
        max(node.start_line, dynamic.start_line - 1),
        dynamic.end_line,
        purpose="dynamic_lookup",
    )
    if not all([site, early_id, branches, lookup]):
        return False
    assert site and early_id and branches and lookup
    before = f.book.records[early_id]["text"]
    if not (
        "rv = self.preprocess_request(" in f.book.records[site]["text"]
        and "before_request_funcs" in before
        and re.search(r"if rv is not None:\s+return rv\b", before)
        and "routing_exception" in f.book.records[branches]["text"]
        and "return self.make_default_options_response(" in f.book.records[branches]["text"]
        and "return self.ensure_sync(self.view_functions[rule.endpoint])(**view_args)"
        in f.book.records[lookup]["text"]
    ):
        return False

    graph = []
    entrance = []
    for edge in path[:-1]:
        graph.append(edge)
        caller = c.node(edge.source)
        if caller.name == "__call__" and c.node(edge.target).name == "wsgi_app":
            entrance.append(f.cite(caller))
        if caller.name == "wsgi_app":
            context = _call(c, caller, "request_context")
            if context and 0 < edge.start_line - context.start_line < 30:
                source = f.book.add(
                    c,
                    caller.path,
                    context.start_line,
                    min(caller.end_line, edge.end_line + 2),
                    purpose="activation",
                )
                if source and "ctx.push()" in f.book.records[source]["text"]:
                    entrance.append(source)
    graph.extend([pre, dispatch, routing, auto, final])
    post = c.node(final.target)
    make = _call(c, post, "make_response")
    process = _call(c, post, "process_response")
    outgoing = None
    if make and process and make.start_line < process.start_line <= make.start_line + 16:
        outgoing = f.book.add(
            c,
            post.path,
            make.start_line,
            min(post.end_line, process.end_line + 2),
            purpose="response",
        )
        graph.extend([make, process])

    if f.intent.short and not f.intent.ru:
        if len(entrance) >= 2:
            f.add(
                "The WSGI entry activates the request context and delegates to full_dispatch_request.",
                entrance,
            )
        f.add(
            "A non-None result from preprocessing skips dispatch, and routing errors or automatic OPTIONS handling can also bypass the view.",
            [site, early_id, branches],
        )
        f.add(
            f"Otherwise {app_class} looks up view_functions[rule.endpoint] at runtime and passes the result to finalize_request.",
            [lookup, site, outgoing],
        )
    else:
        f.add(
            f.say(
                f"Обработчик маршрута вызывается не при каждом запросе. {app_class} переходит к dispatch_request, только если preprocess_request вернул None. Готовый ответ от before_request пропускает этот шаг.",
                "The route handler does not run on every request. A non-None result from a before_request hook skips dispatch_request.",
            ),
            [site, early_id],
            group=f.say("Условие вызова", "Dispatch condition"),
        )
        if len(entrance) >= 2 and not f.intent.branches:
            f.add(
                f.say(
                    f"WSGI-сервер обращается к экземпляру {app_class}. Метод __call__ передаёт управление wsgi_app, где создаётся и активируется контекст запроса, затем выполняется full_dispatch_request.",
                    f"The WSGI server enters {app_class} through __call__. Inside wsgi_app, {app_class} creates and pushes the request context before full_dispatch_request.",
                ),
                entrance,
                group=f.say("Вход", "Entry"),
            )
        f.add(
            f.say(
                "Внутри dispatch_request сначала проверяется ошибка маршрутизации. Для OPTIONS при включённом provide_automatic_options возвращается автоматический ответ.",
                "dispatch_request first checks for a routing error. OPTIONS gets an automatic response when provide_automatic_options is enabled.",
            ),
            [branches],
            group=f.say("Альтернативы", "Alternatives"),
        )
        f.add(
            f.say(
                f"На обычном пути {app_class} выбирает функцию из view_functions по rule.endpoint, оборачивает её через ensure_sync и передаёт аргументы маршрута.",
                f"On the normal path {app_class} looks up view_functions[rule.endpoint], applies ensure_sync and supplies the route arguments.",
            ),
            [lookup],
            group=f.say("Динамический выбор", "Dynamic lookup"),
        )
        if outgoing and not f.intent.branches:
            f.add(
                f.say(
                    "Результат попадает в finalize_request. Там make_response формирует ответ, затем process_response выполняет постобработку.",
                    "The result reaches finalize_request. It is converted by make_response and then post-processed by process_response.",
                ),
                [site, outgoing],
                group=f.say("Завершение", "Response"),
            )
    f.limit(
        "Конкретную функцию определяет регистрация маршрутов приложения. Для проверки URL нужны его правила и view_functions.",
        "The application registers the actual endpoint. Inspect its URL rules and view_functions to identify a specific view.",
    )
    f.book.diagram(graph, unknown=[dynamic])
    return True


def trace(f: Findings, node: Symbol) -> None:
    c = f.c
    path = _chain(c, node, f.intent.question)
    if path:
        f.tools.invoke("trace_path", source=path[0].source, target=path[-1].target)
    if _route_dispatch(f, node, path):
        return
    unknown = [
        ref
        for ref in c.unknown.get(node.id, ())
        if ref.type == "calls" and ref.reason not in {"builtin", "undeclared"}
    ]
    if not path:
        f.add(
            f.say(f"Начальная точка — {node.qualname}.", f"Starting point — {node.qualname}."),
            [f.cite(node)],
        )
        f.limit(
            "Подтверждённую цепочку вызовов построить не удалось. Укажите вызывающий символ или проверьте динамическую настройку.",
            "No resolved call path was found. Name a caller or inspect runtime configuration.",
            partial=True,
        )
    for i, edge in enumerate(path, 1):
        a, b = c.node(edge.source), c.node(edge.target)
        guards = " · ".join(mark["text"] for mark in edge.guards if mark["text"])
        text = f"{a.qualname} → {b.qualname}."
        if guards:
            text += f.say(f" Условие перехода — {guards}.", f" Guard — {guards}.")
        if edge.resolution == "candidate":
            text += f.say(
                " Цель возможна при данной реализации объекта.",
                " The target depends on the receiver implementation.",
            )
        f.add(
            text,
            [f.site(edge), f.book.definition(c, b)],
            group=f.say(f"Шаг {i}", f"Step {i}"),
            kind="fact" if edge.resolution == "resolved" else "inference",
        )
    if node.name == "parse_args":
        text = c.read(node.path, node.start_line, min(node.start_line + 30, node.end_line))["text"]
        if (
            "parser.parse_args" in text
            and "param.handle_parse_result" in text
            and "ctx.args = args" in text
        ):
            f.add(
                f.say(
                    "Парсер разбирает список args. Каждый параметр обрабатывает свой результат через handle_parse_result, а оставшиеся аргументы сохраняются в ctx.args.",
                    "The parser reads args. Each parameter handles its result via handle_parse_result, and remaining arguments are stored on ctx.args.",
                ),
                [f.cite(node)],
            )
            for edge in path:
                parent = c.node(edge.source)
                for marker in parent.meta.get("control", []):
                    if marker["kind"] == "if" and marker["text"] == "args is None":
                        pos = marker["line"]
                        end = min(parent.end_line, pos + 6)
                        if "sys.argv[1:]" in c.read(parent.path, pos, end)["text"]:
                            f.add(
                                f.say(
                                    "Когда аргументы не переданы явно, берётся копия sys.argv[1:] без имени программы.",
                                    "Without explicit arguments the command takes a copy of sys.argv[1:], excluding the program name.",
                                ),
                                [f.book.add(c, parent.path, pos, end, purpose="argument_source")],
                            )
    for mark in [ctrl for ctrl in node.meta.get("control", []) if ctrl["kind"] == "if"][:2]:
        f.add(
            f.say(
                f"В {node.name} есть развилка по условию {mark['text']}.",
                f"{node.name} branches on {mark['text']}.",
            ),
            [f.book.add(c, node.path, mark["line"], min(node.end_line, mark["end"] + 2))],
            group=f.say("Условие", "Condition"),
        )
    if unknown:
        for item in unknown[:2]:
            f.add(
                f.say(
                    f"Цель выражения {item.expression} не установлена статически.",
                    f"Static resolution could not determine the target of {item.expression}.",
                ),
                [f.book.from_location(c.site(item))],
                kind="inference",
                group=f.say("Неопределённость", "Unresolved"),
            )
    f.book.diagram(path, roots=[node.id], unknown=unknown[:6], truncated=len(unknown) > 6)
    f.limit(
        "Цепочка описывает возможный путь по исходникам. Фактический маршрут зависит от входных данных.",
        "The static path is possible. Runtime behavior depends on input.",
    )
