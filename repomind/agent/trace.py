from __future__ import annotations

import re
from collections import deque

from repomind.agent.findings import Findings
from repomind.agent.flow import (
    boundary_priority,
    call_detail,
    closure_steps,
    feeds_result,
    invocation,
    terminal,
)
from repomind.analysis.conditions import guard_labels
from repomind.analysis.linker import Edge, Unknown
from repomind.analysis.parser import Symbol
from repomind.search.corpus import Corpus
from repomind.search.graph import trace_paths
from repomind.search.lexicon import lexemes, query_terms
from repomind.search.retrieval import exact_symbols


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


def _computed_key(expression: str) -> bool:
    """A fixed hook such as env['debug'] is weaker evidence than routes[request.path]."""
    keys = re.findall(r"\[([^\[\]]+)\]", expression)
    return any(
        not re.fullmatch(r"""(?:b?['"].*['"]|[-+]?\d+|None|True|False)""", key.strip())
        for key in keys
    )


def _handler_target(c: Corpus, center: Symbol, question: str) -> Symbol:
    """Follow a router to its dispatch table only when the question asks about the handler."""
    if not re.search(
        r"\b(?:обработчик\w*|маршрут\w*|handler\w*|route\w*|endpoint\w*|callback\w*|dispatch)\b",
        question,
        re.I,
    ):
        return center
    wave = {center.id}
    visited = set()
    fixed: set[str] = set()
    for depth in range(4):
        lookups = [
            (key, ref.expression)
            for key in wave
            for ref in c.unknown.get(key, ())
            if ref.reason == "dynamic_dispatch"
        ]
        matched = {key for key, expression in lookups if _computed_key(expression)}
        if matched:
            return c.node(next(iter(matched))) if len(matched) == 1 else center
        fixed.update(key for key, _ in lookups)
        if depth == 3:
            break
        visited.update(wave)
        wave = {
            e.target
            for key in wave
            for e in c.outgoing[key]
            if e.type == "calls"
            and e.resolution == "resolved"
            and e.target not in visited
            and c.node(e.target).parent_id == center.parent_id
        }
        if not wave or len(wave) > 20:
            break
    return c.node(next(iter(fixed))) if len(fixed) == 1 else center


def _chain(c: Corpus, center: Symbol, question: str) -> list[Edge]:
    entry = _entry(c, center)
    named = sorted(
        (
            s
            for s in exact_symbols(c, question)
            if s.kind in {"function", "method"}
            and c.file(s.path).role == "implementation"
            and (s.id == center.id or s.name in question)
        ),
        key=lambda n: question.find(n.name),
    )
    if len(named) >= 2:
        for first in named[:3]:
            for last in reversed(named[-3:]):
                if first.id != last.id and (paths := trace_paths(c, first.id, last.id)[0]):
                    for candidate in paths:
                        if center.id in {first.id, *(e.target for e in candidate)}:
                            return candidate
    terms = set(query_terms(question))
    visited = {center.id}
    path: list[Edge] = []
    if entry.id != center.id:
        paths, _ = trace_paths(c, entry.id, center.id)
        if paths:
            path = paths[0]
            visited.update(e.source for e in path)
            if any(u.reason == "dynamic_dispatch" for u in c.unknown.get(center.id, ())):
                return path
    node = center
    while len(path) < 6:
        edges = [
            e
            for e in c.outgoing.get(node.id, ())
            if e.target not in visited
            and (
                e.type == "calls"
                or (e.type == "references" and "property" in c.node(e.target).decorators)
            )
        ]
        if not edges:
            break

        def weight(e: Edge, node: Symbol = node) -> tuple[int, bool, int]:
            target = c.node(e.target)
            words = set(lexemes(target.name))
            names = terms.intersection(words)
            forwards = target.name == node.name or e.method.startswith(
                ("annotation.", "context.", "async_context.")
            )
            in_return = any(
                ctrl["kind"] == "return" and ctrl["line"] <= e.start_line <= ctrl["end"]
                for ctrl in node.meta.get("control", [])
            )
            returned = [
                ctrl["text"]
                for ctrl in node.meta.get("control", [])
                if ctrl["kind"] == "return"
                and ctrl["text"].isidentifier()
                and 0 < ctrl["line"] - e.end_line <= 4
            ]
            result_used = False
            if returned:
                body = c.read(e.path, e.start_line, e.start_line)["text"]
                result_used = any(
                    re.search(
                        rf"^\s*{re.escape(key)}\s*=\s*(?:await\s+)?{re.escape(e.expression)}\s*\(",
                        body,
                    )
                    for key in returned
                )
            downstream = {
                w
                for link in (*c.outgoing.get(target.id, ()), *c.unknown.get(target.id, ()))
                if link.type == "calls"
                for w in lexemes(link.expression)
            }
            return (
                5 * len(names)
                + 3 * len(terms & downstream)
                + 6 * forwards
                + 7 * in_return
                + 14 * result_used
                + 2 * (target.kind == "method")
                + 2 * (target.parent_id == node.parent_id)
                - 3 * (target.kind == "class")
                - 2 * (target.name.startswith("_"))
                - 2 * len(e.guards),
                e.resolution == "resolved",
                -e.start_line,
            )

        edge = max(edges, key=weight)
        if path and weight(edge)[0] < 1:
            break
        path.append(edge)
        node = c.node(edge.target)
        visited.add(node.id)
    return path


def _surround(f: Findings, source: Symbol, line: int, end: int) -> str | None:
    if source.end_line - source.start_line < 18:
        return f.cite(source)
    return f.book.add(
        f.c,
        source.path,
        max(source.start_line, line - 3),
        min(source.end_line, end + 3),
        purpose="flow",
    )


def _supporting(f: Findings, path: list[Edge]) -> tuple[list[Edge], list[Unknown]]:
    """Keep preparation, dispatch and runtime boundaries together without merging edge types."""
    c = f.c
    supplemental = []
    boundary: list[Unknown] = []
    for index, edge in enumerate(path):
        source = c.node(edge.source)
        lo = edge.start_line
        neighbors = [
            e
            for e in c.outgoing[source.id]
            if e.type == "calls"
            and e.target != edge.target
            and 0 < edge.start_line - e.start_line <= 18
            and c.node(e.target).kind in {"method", "function"}
            and e.expression.startswith(("self.", "cls."))
            and not c.node(e.target).name.startswith("_")
        ]
        if neighbors:
            lo = neighbors[0].start_line
            for nearby in neighbors[:2]:
                helper = c.node(nearby.target)
                supplemental.append(nearby)
                # The preceding call may itself perform a necessary setup step.
                if edge.start_line - nearby.end_line <= 2:
                    f.book.definition(c, helper)
                    for child in c.outgoing[helper.id]:
                        if child.type == "calls" and helper.end_line - child.end_line <= 4:
                            _surround(f, helper, child.start_line, child.end_line)
                            supplemental.append(child)
        _surround(f, source, lo, edge.end_line)
        if index + 1 < len(path):
            continue
        target = c.node(edge.target)
        if target.end_line - target.start_line <= 30:
            f.cite(target)
    nodes = list(dict.fromkeys([e.source for e in path] + [path[-1].target] if path else []))
    terms = {w for w in query_terms(f.intent.question) if len(w) >= 4}
    ranked = []
    for key in reversed(nodes):
        parent = c.node(key)
        for ref in c.unknown.get(key, ()):
            if ref.type != "calls" or ref.reason in {
                "builtin",
                "undeclared",
                "external_or_missing",
            }:
                continue
            # A translated message in format(...) can contain all the query terms.
            # Rank the callable, never strings embedded in its receiver.
            expr = (
                ref.expression if "(" not in ref.expression else ref.expression.rsplit(".", 1)[-1]
            )
            relevant = len(terms.intersection(lexemes(expr)))
            dynamic = ref.reason in {"dynamic_dispatch", "dynamic_lookup"}
            exit_call = any(
                ctrl["kind"] == "return" and ctrl["line"] <= ref.start_line <= ctrl["end"]
                for ctrl in parent.meta.get("control", [])
            )
            feeds = feeds_result(parent, ref)
            priority = boundary_priority(parent, ref)
            if dynamic or exit_call or relevant or feeds or priority > 2:
                ranked.append(
                    (6 * relevant + 4 * dynamic + 3 * exit_call + 9 * feeds + priority, parent, ref)
                )
    for _, parent, ref in sorted(ranked, key=lambda item: -item[0]):
        if any(
            other.source == ref.source and other.start_line == ref.start_line for other in boundary
        ):
            continue
        _surround(f, parent, max(parent.start_line, ref.start_line - 5), ref.end_line)
        boundary.append(ref)
        if len(boundary) >= 3:
            break
    return supplemental, boundary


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


def _closures(f: Findings, node: Symbol) -> bool:
    """A decorator can return a nested callable. The caller supplies its invocation order."""
    c = f.c
    requested = exact_symbols(c, f.intent.question)
    if node.kind != "function" or node not in requested:
        return False
    factories = []
    for fn in requested:
        if fn.kind != "function" or fn.path != node.path or fn.parent_id != node.parent_id:
            continue
        returned = {ctrl["text"] for ctrl in fn.meta.get("control", []) if ctrl["kind"] == "return"}
        closures = [
            c.node(edge.target)
            for edge in c.outgoing[fn.id]
            if edge.type == "contains"
            and c.node(edge.target).name in returned
            and c.node(edge.target).kind == "function"
        ]
        if closures:
            factories.append((fn, closures[0]))
    if len(factories) < 2 or not any(fn == node for fn, _ in factories):
        return False
    graph = []
    for factory, closure in factories[:2]:
        f.tools.invoke("neighbors", node_id=closure.id, direction="out", depth=1, types=["calls"])
        start = max(factory.start_line, closure.start_line - 3)
        end = min(factory.end_line, closure.end_line + 5, start + 70)
        site = f.book.add(c, closure.path, start, end, purpose="closure")
        where = f.book.definition(c, factory)
        exit_site = next(
            (
                ctrl
                for ctrl in factory.meta["control"]
                if ctrl["kind"] == "return" and ctrl["text"] == closure.name
            ),
            None,
        )
        final = (
            f.book.add(c, closure.path, exit_site["line"], exit_site["end"], purpose="return")
            if exit_site
            else None
        )
        f.add(
            f.say(
                f"{factory.qualname} может вернуть вложенную функцию {closure.name}.",
                f"{factory.qualname} can return the nested function {closure.name}.",
            ),
            [where, site, final],
        )
        closure_steps(f, factory, closure, site)
        for edge in c.outgoing[factory.id]:
            if edge.type == "contains" and edge.target == closure.id:
                graph.append(edge)
        for edge in c.outgoing[closure.id]:
            helper = c.node(edge.target)
            if edge.type != "calls" or helper.kind != "function" or helper.path != factory.path:
                continue
            graph.append(edge)
            body = f.cite(helper)
            statement = f.site(edge)
            values = []
            if body:
                record = f.book.records[body]
                for action in helper.meta.get("actions", ()):
                    if (
                        action["end"] <= record["end_line"]
                        and len(action["text"]) < 125
                        and not any(g.get("outer_omitted") for g in action["guards"])
                    ):
                        values.append(" · ".join([*guard_labels(action["guards"]), action["text"]]))
            detail = " → ".join(values[:3])
            if len(detail) > 400:
                detail = ""
            message = f"{closure.qualname} → {helper.qualname}."
            if detail:
                message += f" {detail}."
                f.hint(message, [statement, body])
            f.add(
                message,
                [statement, body],
                kind="inference",
                priority=4 if detail else 0,
            )
    f.book.diagram(graph)
    f.limit(
        "Порядок применения зависит от места декорирования. Между фабриками нет доказанного прямого вызова.",
        "Application order depends on the decorated site. A direct call between the factories has not been established.",
    )
    return True


def trace(f: Findings, node: Symbol) -> None:
    c = f.c
    if _closures(f, node):
        return
    if not f.intent.selected:
        node = _handler_target(c, node, f.intent.question)
        f.selected = node.id
    path = _chain(c, node, f.intent.question)
    if path:
        f.tools.invoke(
            "trace_path",
            source=path[0].source,
            target=path[-1].target,
            types=list(dict.fromkeys(edge.type for edge in path)),
        )
    if _route_dispatch(f, node, path):
        for claim in f.claims:
            f.hint(claim["text"], claim["evidence_ids"])
            f.highlights.append((3, claim))
        return
    additional, unknown = _supporting(f, path)
    if not unknown:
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
        guards = " · ".join(guard_labels(edge.guards))
        text = f"{a.qualname} → {b.qualname}."
        expr, support = call_detail(f, a, edge)
        sites_on_edge = f.book.edge_sources(edge)
        if not sites_on_edge:
            f.partial = True
            continue
        if i == 1 and (root := f.book.definition(c, a)):
            sites_on_edge.append(root)
        ids = [*sites_on_edge, f.book.definition(c, b), *support]
        if expr != edge.expression:
            text += f" {expr}."
        if edge.type == "references":
            text += f.say(
                " Чтение свойства через дескриптор.", " Property access through a descriptor."
            )
        if guards:
            text += f.say(f" Условие перехода — {guards}.", f" Guard — {guards}.")
        if edge.resolution == "candidate":
            text += f.say(
                " Цель возможна при данной реализации объекта.",
                " The target depends on the receiver implementation.",
            )
        f.hint(f"{a.qualname} → {b.qualname} ({edge.resolution}) | {guards} {expr}", ids)
        f.add(
            text,
            ids,
            group=f.say(f"Шаг {i}", f"Step {i}"),
            kind="fact" if edge.resolution == "resolved" else "inference",
            priority=4 if support or edge.guards else 2,
        )
        for helper in additional:
            if helper.source == edge.source or not any(
                preparatory.source == edge.source and preparatory.target == helper.source
                for preparatory in additional
            ):
                continue
            before = c.node(helper.source)
            code, sites = invocation(f, before, helper, preparation=True)
            if not sites:
                continue
            support_ids = [f.book.definition(c, before), *sites]
            message = f"{before.qualname} — {code}."
            f.add(
                message,
                support_ids,
                kind="inference" if helper.resolution == "candidate" else "fact",
                group=f.say("Подготовка", "Preparation"),
                priority=5,
            )
            f.hint(message, support_ids)
    if path:
        terminal(f, c.node(path[-1].target))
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
            actor = c.node(item.source)
            expression, refs = invocation(f, actor, item)
            if not refs:
                continue
            f.hint(f"{actor.qualname} | {expression} (dynamic or unresolved)", refs)
            f.add(
                f.say(
                    f"{actor.qualname} — {expression}. Конкретная цель не установлена статически.",
                    f"{actor.qualname} — {expression}. Static resolution could not determine the target.",
                ),
                refs,
                kind="inference",
                group=f.say("Неопределённость", "Unresolved"),
                priority=boundary_priority(actor, item),
            )
    f.book.diagram(
        [*path, *additional], roots=[node.id], unknown=unknown[:6], truncated=len(unknown) > 6
    )
    f.limit(
        "Цепочка описывает возможный путь по исходникам. Фактический маршрут зависит от входных данных.",
        "The static path is possible. Runtime behavior depends on input.",
    )
