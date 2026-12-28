from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from repomind.agent.comparison import differences
from repomind.agent.context import conversation_context, source_cost
from repomind.agent.evidence import EvidenceBook, verify
from repomind.agent.findings import Findings, ask, direct_operation, routine_read
from repomind.agent.impact import impact
from repomind.agent.intent import ambiguous, route
from repomind.agent.planning import plan
from repomind.agent.provider import Generator, default_usage
from repomind.agent.structure import architecture
from repomind.agent.supplement import supplement
from repomind.agent.tools import EventCallback, StopGathering, Toolbox
from repomind.agent.trace import trace
from repomind.analysis.conditions import guard_labels
from repomind.config import PROMPT_VERSION, TOOL_VERSION
from repomind.errors import Problem, provider_error
from repomind.ingest.content import redact
from repomind.ingest.github import GitHub
from repomind.search.corpus import Corpus, Data
from repomind.search.lexicon import tokens
from repomind.search.retrieval import RANKING_VERSION, Retriever, Search


@dataclass
class Result:
    mode: str
    answer: Data
    usage: Data
    audit: Data
    versions: Data
    selected: str | None = None
    changes: list[Data] = field(default_factory=list)


def _insufficient(f: Findings) -> None:
    if re.search(r"(?i)обсужден|автор|discussion|author", f.intent.question):
        f.limit(
            "Исходники не подтверждают мотив авторов. Нужна явная запись в обсуждении или сообщении коммита.",
            "The code does not establish author intent. Provide a discussion or commit that states the reason.",
        )
    elif re.search(r"(?i)обработчик|маршрут|route|\bview\b|endpoint|handler", f.intent.question):
        method = re.search(
            r"\b(?:GET|HEAD|POST|PUT|DELETE|CONNECT|OPTIONS|TRACE|PATCH)\b", f.intent.question
        ) or re.search(
            r"(?i)\b(?:get|head|post|put|delete|connect|options|trace|patch)\s+/",
            f.intent.question,
        )
        path = re.search(r"(?<![\w/])/(?!/)", f.intent.question)
        missing = []
        if not method:
            missing.append(f.say("HTTP-метод", "HTTP method"))
        if not path:
            missing.append(f.say("путь запроса", "request path"))
        message = f.say(
            "Нужны правила маршрутизации и зарегистрированные обработчики вашего приложения. Откройте снимок с кодом регистрации.",
            "The application's registered routes and handlers are missing. Open a snapshot containing the route registration.",
        )
        if missing:
            message += f.say(
                f" Укажите {' и '.join(missing)}.", f" Specify the {' and '.join(missing)}."
            )
        f.limitations.append(message)
    elif re.search(
        r"(?i)\b(?:argv|arguments?|flags?|command line|options?)\b|флаг|аргумент|командн\w+ строк|параметр\w+ запуск",
        f.intent.question,
    ):
        f.limit(
            "В исходниках нет фактической командной строки этого запуска. Нужен обезличенный список argv или журнал запуска со скрытыми секретами.",
            "The actual arguments of that invocation are absent. Provide a redacted argv list or the command line from the run log without secrets.",
        )
    elif re.search(r"(?i)proxy|proxies|прокси", f.intent.question):
        f.limit(
            "Адрес прокси зависит от окружения и параметров вызова. Нужны пример URL назначения, параметры запроса и настройки прокси без учётных данных.",
            "The actual proxy depends on the destination and request environment. Provide a sample URL, request options and redacted proxy settings without credentials.",
        )
    elif re.search(r"(?i)тайм.?аут|timeout|time limit|время ожидания", f.intent.question):
        f.limit(
            "По коду библиотеки нельзя установить тайм-аут вашего вызова. Покажите пример вызова с параметром timeout и конфигурацию клиента без секретов.",
            "The library does not establish your actual timeout. Provide the calling code with its timeout argument and redacted client configuration.",
        )
    elif re.search(r"(?i)терминал|terminal|столбц|columns", f.intent.question):
        f.limit(
            "Состояние терминала во время запуска неизвестно. Нужен обезличенный журнал с измеренным размером терминала и параметрами сеанса.",
            "The runtime terminal settings are unknown. Provide a redacted trace with the detected terminal size and session settings.",
        )
    elif re.search(
        r"(?i)сколько|вчера|запуск|логах|last run|yesterday|observed|which user|how many",
        f.intent.question,
    ):
        f.limit(
            "Исходники не содержат записи о конкретном выполнении. Укажите интервал и предоставьте обезличенный журнал событий или трассировку этого запуска.",
            "A specific execution is not recorded in source. Specify the time window and provide a redacted event log or trace of that invocation.",
        )
    else:
        f.limit(
            "В снимке нет данных о фактической конфигурации среды. Уточните параметр и предоставьте публичный пример конфигурации без секретов.",
            "The deployed configuration is missing. Identify the parameter and provide a public configuration example without secrets.",
        )


def _empty(f: Findings) -> None:
    scope = f.c.snapshot.scope or "/"
    f.limit(
        f"В области {scope} не нашлось достаточных оснований. Уточните имя, путь или расширьте область импорта.",
        f"No supporting source was found in {scope}. Specify an identifier or path, or import a wider scope.",
    )


def _comparison(f: Findings) -> bool:
    if not f.book.base:
        f.question = f.say(
            "Какую исходную версию этого проекта сравнить с открытой? Выберите снимок на вкладке «Изменения».",
            "Which base version should be compared with the current snapshot? Select it in Changes.",
        )
        return False
    differences(f)
    comparison = f.tools.comparison
    assert comparison is not None
    if not comparison.changes:
        if comparison.summary["common_scope"] is not None:
            base = f.book.base
            path = next(
                (
                    p
                    for p in f.c.files
                    if p in base.files and f.c.file(p).line_count and base.file(p).line_count
                ),
                None,
            )
            if path:
                a = f.book.add(base, path, 1, 1, purpose="manifest")
                b = f.book.add(f.c, path, 1, 1, purpose="manifest")
                f.add(
                    f.say(
                        f"По манифестам общих файлов различий нет. Пример совпадающего файла — {path}.",
                        f"The manifests agree for the common set of indexed files, including {path}.",
                    ),
                    [a, b],
                )
                if comparison.summary["incomplete"]:
                    f.limit(
                        "Области или полнота индексов различаются.",
                        "The scopes or index coverage differ.",
                        partial=True,
                    )
            elif not f.limitations:
                _empty(f)
        return False
    return bool(f.claims)


def _test_report(f: Findings, report: Data | None) -> None:
    if not report:
        f.limit(
            "Для этого ответа тесты не запускались. Анализ статический. Отдельных результатов в этой сессии нет.",
            "No tests ran for this answer. The analysis is static and this session has no separate results.",
        )
        return
    else:
        f.extra["test_report"] = report
        f.limit(
            f"Сам анализ статический. Последний отдельный запуск профиля {report['profile_id']} на {f.c.snapshot.sha} — {report['status']}. Он подтверждает только перечисленные проверки.",
            f"Source analysis is static. The last separate run of {report['profile_id']} at {f.c.snapshot.sha} returned {report['status']}. Only those checks are covered.",
        )
    for item in report.get("checks", [])[:10]:
        path, _, name = item["name"].partition("::")
        for symbol in f.c.by_path.get(path, ()):
            if name.split("::")[-1].split("[")[0] == symbol.name and f.c.file(path).role == "test":
                f.add(
                    f.say(
                        f"Проверка из отчёта — {symbol.qualname} в {path}.",
                        f"The report lists {symbol.qualname} in {path}.",
                    ),
                    [f.cite(symbol)],
                )
                break


def _gather(f: Findings, history: list[Data], report: Data | None) -> bool:
    intent = f.intent
    if intent.mode == "compare":
        if f.book.base and f.tools.maximum >= 2:
            f.tools.invoke("search_code", query=intent.question)
        return _comparison(f)
    if intent.tested:
        _test_report(f, report)
        return False
    if intent.unavailable:
        _insufficient(f)
        return False
    f.tools.invoke("search_code", query=intent.question)
    search = f.tools.queries[0]
    if f.tools.variant != "B4":
        f.add_context(search, limit=7)
        if not search.fragments:
            _empty(f)
            return False
        frag = search.fragments[0]
        f.add(
            f.say(
                f"Первый найденный фрагмент — {frag.symbol or frag.path}.",
                f"The top match is {frag.symbol or frag.path}.",
            ),
            [next(iter(f.book.records), None)],
        )
        return True
    candidates = ambiguous(f.c, intent, search)
    if candidates:
        f.tools.invoke("resolve_symbol", name=candidates[0].name)
        f.choices = [f.c.definition(n) for n in candidates]
        f.question = f.say(
            f"Какое определение {candidates[0].name} вы имеете в виду? Выберите путь и класс.",
            f"Which definition of {candidates[0].name} do you mean? Select a path and class.",
        )
        return False
    if not search.fragments and history and intent.follow_up:
        query = history[-1].get("symbol")
        if query and query != intent.question:
            f.tools.invoke("search_code", query=query)
            search = f.tools.queries[-1]
    if intent.architecture:
        architecture(f)
        return bool(f.claims)
    node = f.pick(search)
    focus = routine_read(f, node, search) if node else None
    if node:
        f.selected = node.id
        # Always read the selected implementation again in this run.
        end = f.c.definition(node)["end_line"]
        if intent.mode == "ask":
            end = focus.header_end if focus else min(node.end_line, node.start_line + 39)
        f.tools.invoke(
            "read_source",
            file_id=f.c.file(node.path).id,
            start_line=node.start_line,
            end_line=end,
        )
        if focus and focus.body_start:
            f.tools.invoke(
                "read_source",
                file_id=f.c.file(node.path).id,
                start_line=focus.body_start,
                end_line=node.end_line,
            )
    if intent.history:
        path = node.path if node else search.fragments[0].path if search.fragments else None
        if not path or not f.tools.github:
            f.limit(
                "Нужны путь к файлу и доступная история коммитов.",
                "Select a file and make its commit history available.",
            )
            return False
        data = f.tools.invoke("get_history", path=path)
        f.extra["history"] = {**data, "path": path}
        f.limit(
            f"Просмотрено коммитов по пути {path} — {len(data['items'])}. Первое появление и мотив автора требуют проверки соседних версий и сообщения коммита.",
            f"Reviewed {len(data['items'])} commits for {path}. Establishing first appearance or intent requires adjacent revisions and explicit commit evidence.",
            partial=True,
        )
        if node:
            f.add(
                f.say(
                    f"В целевой версии есть {node.qualname}.",
                    f"The target revision contains {node.qualname}.",
                ),
                [f.cite(node)],
            )
        return False
    if not node and (intent.mode != "ask" or not search.fragments):
        _empty(f)
        return False
    if intent.mode == "trace" and node:
        trace(f, node)
    elif intent.mode == "impact" and node:
        impact(f, node)
    elif intent.mode == "plan" and node:
        plan(f, node)
    else:
        ask(f, node, search, focus)
    if focus and f.claims and not f.partial:
        if node and not f.book.trimmed and not history:
            f.complete_operation = direct_operation(node, intent.question)
        return True
    if not f.claims:
        _empty(f)
        return False
    # Extra context is useful for synthesis, but never let a noisy neighbor displace a required range.
    if intent.mode == "ask" and node:
        # A direct location question usually needs the implementation and one corroborating site.
        direct = re.match(r"(?i)^(where|где)\b", f.intent.question)
        f.add_context(search, limit=3 if direct else 6, max_bytes=3600 if direct else 5400)
    elif f.partial or not node or len(f.book.blocks()) < 2:
        f.add_context(search, limit=6, max_bytes=4600)
    return True


def _payload(f: Findings, history: list[Data], prior_summary: str) -> Data:
    body: Data = {
        "language": "ru" if f.intent.ru else "en",
        "mode": f.intent.mode,
        "question": f.intent.question,
        "repository": f.c.repo.name,
        "target": f.c.snapshot.sha,
        "scope": f.c.snapshot.scope or "/",
        "sources": f.book.blocks(),
    }
    if history:
        body["history"] = history
    if prior_summary:
        body["earlier_selections"] = prior_summary[:400]
    if f.selected:
        body["selected_symbol"] = f.c.node(f.selected).qualname
    if f.intent.short:
        body["brief"] = True
    if f.intent.mode == "trace" and f.book.graph:
        body["static_calls"] = [
            [
                f.c.node(edge["source"]).name,
                edge["expression"],
                guard_labels(edge["guards"]),
                edge["resolution"],
            ]
            for edge in f.book.graph["edges"][:12]
            if edge["type"] == "calls"
        ]
        properties = [
            [f.c.node(edge["source"]).name, edge["expression"]]
            for edge in f.book.graph["edges"][:12]
            if edge["type"] == "references"
        ]
        if properties:
            body["property_reads"] = properties
        body["dynamic_targets"] = [row["expression"] for row in f.book.graph["unresolved"][:4]]
    if f.book.base:
        body["base"] = f.book.base.snapshot.sha
        body["comparison"] = {
            key: value
            for key, value in f.extra.get("comparison", {}).items()
            if key not in {"base", "target"}
        }
    if f.intent.architecture:
        body["focus"] = "module boundaries, imports and their concrete uses"
    if f.hints and f.tools.variant == "B4":
        body["hints"] = f.hints
    if f.tools.queries:
        body["matches"] = [
            {
                "name": frag.symbol,
                "file_id": f.c.file(frag.path).id,
                "node_id": frag.node_id,
                "path": frag.path,
                "lines": [frag.start_line, frag.end_line],
            }
            for frag in f.tools.queries[0].fragments[:6]
        ]
    return body


def _compact_tool(data: Data) -> str:
    # Metadata from tools helps navigate. It never grants citation rights by itself.
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))[:2800]


def _known_citations(raw: object, defects: list[str], book: EvidenceBook) -> bool:
    """Keep independent observations only for valid drafts with known sources."""
    if not isinstance(raw, dict) or any(not fault.startswith("claim-") for fault in defects):
        return False
    claims = raw.get("claims")
    return (
        bool(claims)
        and isinstance(claims, list)
        and all(
            isinstance(claim, dict)
            and not claim.get("origin")
            and isinstance(claim.get("evidence_ids"), list)
            and claim["evidence_ids"]
            and all(
                isinstance(eid, str) and eid in book.records and eid not in book.diagram_only
                for eid in claim["evidence_ids"]
            )
            for claim in claims
        )
    )


def _generate(
    generator: Generator,
    f: Findings,
    history: list[Data],
    summary: str,
    notes: list[str],
    usage: Data,
) -> Data:
    tools = f.tools
    correction = None
    prior_claims: list[str] = []
    tool_results: list[Data] = []
    max_calls = f.c.db.settings.limits.generations
    checked: Data | None = None
    can_supplement = False
    rejected = 0
    for attempt in range(max_calls):
        if tools.check:
            tools.check()
        can_use = (
            attempt + 2 < max_calls
            and not correction
            and len(tools.trail) < tools.maximum
            and tools.variant == "B4"
            and not f.complete_operation
            and not (f.intent.mode == "compare" and not f.partial and f.claims)
            and not (f.intent.mode in {"impact", "plan"} and not f.partial and len(f.claims) >= 3)
            and not (f.intent.architecture and f.book.graph and len(f.claims) >= 2)
            and not (
                f.intent.mode == "trace" and f.book.graph and len(f.claims) >= 3 and not f.partial
            )
            and not (
                f.intent.mode == "ask"
                and f.selected
                and not f.partial
                and re.match(r"(?i)^(where|где)\b", f.intent.question)
            )
        )
        allowed = tools.allowed if can_use else []
        payload = _payload(f, history, summary)
        if tool_results:
            payload["recent_tool_results"] = tool_results[-2:]
        if correction and prior_claims:
            # Only data from this attempt may appear in a repair. No model output enters
            # the instruction message and no previous source ID is granted citation rights.
            payload["previous_draft"] = prior_claims
        if len(json.dumps(payload, ensure_ascii=False).encode()) > 21000:
            payload.pop("history", None)
            payload.pop("earlier_selections", None)
        before = usage["generations"]
        try:
            raw = generator.generate(payload, allowed, correction=correction)
        except Problem as ex:
            if checked is None or ex.code not in {"GENERATION_LIMIT", "BUDGET_EXHAUSTED"}:
                raise
            usage.update(stop=ex.code, rejected=rejected, corrections=0)
            checked["limitations"].append(
                f.say(
                    "Оставшегося времени или бюджета не хватило на повторную генерацию.",
                    "The remaining time or budget was insufficient for another generation.",
                )
            )
            break
        if usage["generations"] == before:
            usage["generations"] += 1
        if isinstance(raw, dict):
            raw = dict(raw)
            action = raw.pop("tool", None)
            args = raw.pop("arguments", None)
            if action and action in allowed:
                try:
                    params = json.loads(args) if isinstance(args, str) else args
                    if not isinstance(params, dict):
                        raise TypeError
                    result = tools.invoke(action, **params)
                    tool_results.append({"name": action, "result": _compact_tool(result)})
                except StopGathering as stop:
                    notes.append(
                        f.say(
                            "Исследование остановлено по лимиту или из-за повторов.",
                            "Stopped gathering evidence because of a limit or repeated request.",
                        )
                    )
                    usage["stop"] = str(stop)
                    correction = ["Finish with the available evidence."]
                except (TypeError, ValueError, Problem):
                    correction = ["Invalid tool arguments. Finish using the available evidence."]
                continue
            if action:
                raw = {}
        checked, defects = verify(raw, f.book, f.intent.ru, notes=[*notes, *f.limitations])
        can_supplement = not defects or _known_citations(raw, defects, f.book)
        if not defects or correction:
            usage["rejected"] = len(defects)
            break
        correction = defects
        rejected = len(defects)
        if isinstance(raw, dict) and isinstance(raw.get("claims"), list):
            prior_claims = [
                redact(str(item.get("text", ""))[:350]) if isinstance(item, dict) else ""
                for item in raw["claims"][:5]
            ]
        usage["corrections"] = 1
    if checked is None:
        checked, _ = verify({}, f.book, f.intent.ru, notes=[*notes, *f.limitations])
    if can_supplement:
        supplement(f, checked)
    return checked


def _first(c: Corpus, search: Search) -> list[Data]:
    return [
        {
            "id": f.id,
            "path": f.path,
            "sha": c.snapshot.sha,
            "start": f.start_line,
            "end": f.end_line,
            "clipped": f.clipped,
        }
        for f in search.fragments
    ]


def analyze(
    retriever: Retriever,
    question: str,
    *,
    mode: str = "auto",
    base: Corpus | None = None,
    selected: str | None = None,
    history: list[Data] | None = None,
    summary: str = "",
    generator: Generator | None = None,
    usage: Data | None = None,
    variant: str = "B4",
    on_event: EventCallback | None = None,
    check: Callable[[], None] | None = None,
    github: GitHub | None = None,
    report: Data | None = None,
    diagnostics: Data | None = None,
) -> Result:
    start = time.monotonic()
    c = retriever.corpus
    config = c.db.settings
    usage = usage if usage is not None else default_usage()
    history = history or []
    intent = route(question, mode, selected=selected, history=history, corpus=c)
    if base and (intent.mode != "compare" or base.repo.external_id != c.repo.external_id):
        raise Problem("INCOMPATIBLE_SNAPSHOTS", "Неверная пара снимков.", 409)
    if intent.selected and intent.selected not in c.nodes:
        raise Problem("INVALID_SYMBOL", "Символ не принадлежит выбранной версии.")
    book = EvidenceBook(
        c, base, count=source_cost if generator else tokens, limit=config.limits.source_tokens
    )
    tools = Toolbox(
        book,
        retriever,
        intent.mode,
        selected=intent.selected,
        github=github,
        variant=variant,
        on_event=on_event,
        check=check,
    )
    if diagnostics is not None:
        # The offline evaluator must keep the original trajectory even on provider timeout.
        diagnostics["tools"] = tools.trail
    f = Findings(intent, tools)
    if on_event:
        on_event("progress", "search", {})
    try:
        use_generator = _gather(f, history, report)
    except StopGathering as stop:
        usage["stop"] = str(stop)
        f.limit(
            "Достигнут предел исследования. Уточните путь или символ.",
            "Investigation stopped at its limit. Narrow the path or symbol.",
            partial=True,
        )
        use_generator = bool(book.records)
    if diagnostics is not None and tools.queries:
        diagnostics["first"] = _first(c, tools.queries[0])
        diagnostics["retrieval"] = [query.audit for query in tools.queries]
    if check:
        check()
    notes = []
    if c.snapshot.status == "partial":
        notes.append(
            f.say(
                "Снимок неполный. Проверьте отчёт о пропусках.",
                "Snapshot coverage is incomplete. Inspect the exclusions report.",
            )
        )
    for warning in {note for query in tools.queries for note in query.warnings}:
        if warning == "VECTOR_UNAVAILABLE":
            notes.append(
                f.say("Векторный поиск временно недоступен.", "Vector search is unavailable.")
            )
        elif warning == "RERANKER_UNAVAILABLE":
            notes.append(
                f.say(
                    "Модель переранжирования не ответила. Сохранён исходный порядок.",
                    "The reranker was unavailable. The original ranking was retained.",
                )
            )
    try:
        if use_generator and generator:
            if on_event:
                on_event("progress", "generate", {})
            try:
                recent, prior = conversation_context(history, summary, config.limits.history_tokens)
                answer = _generate(
                    generator,
                    f,
                    recent,
                    prior,
                    notes,
                    usage,
                )
            except Problem as exc:
                if exc.code not in {"BUDGET_EXHAUSTED", "GENERATION_LIMIT"}:
                    raise
                usage["stop"] = exc.code
                f.limit(
                    "Генерация остановлена по лимиту. Показаны только статически проверенные фрагменты.",
                    "A budget limit stopped generation. Only statically checked material is shown.",
                    partial=True,
                )
                answer, _ = verify(f.draft(), book, intent.ru, notes=notes)
                answer["generation"] = "limited"
            answer.setdefault("generation", "model")
        else:
            if config.generator == "disabled" and use_generator:
                raise provider_error()
            answer, defects = verify(f.draft(), book, intent.ru, choices=f.choices, notes=notes)
            usage["rejected"] = len(defects)
            answer["generation"] = "extractive" if use_generator else "system"
    except Problem as exc:
        usage.update(
            tools=len(tools.trail),
            source_tokens=book.consumed,
            duration_ms=round((time.monotonic() - start) * 1000),
        )
        if tools.queries:
            exc.details = {"materials": tools.queries[0].rows(c)[:5], "usage": usage}
        else:
            exc.details = {"usage": usage}
        raise
    if on_event:
        on_event("progress", "validate", {"evidence_count": len(answer["evidence"])})
    answer.update(f.extra)
    usage.update(
        tools=len(tools.trail),
        source_tokens=book.consumed,
        duration_ms=round((time.monotonic() - start) * 1000),
    )
    audit = {
        "language": "ru" if intent.ru else "en",
        "variant": variant,
        "tools": tools.trail,
        "retrieval": [query.audit for query in tools.queries],
        "first": _first(c, tools.queries[0]) if tools.queries else [],
        "context": [book.public(key) for key in book.records if key not in book.diagram_only],
        "diagram_only": [book.public(key) for key in book.records if key in book.diagram_only],
        "omitted": "context_limit" if book.trimmed else "ranking",
    }
    versions = {
        "index": c.snapshot.index_version,
        "encoder": c.snapshot.manifest["versions"]["encoder"],
        "model": config.model_name if generator else config.generator,
        "tools": TOOL_VERSION,
        "prompt": PROMPT_VERSION,
        "rrf_k": config.rrf_k,
        "ranking": RANKING_VERSION,
        "prices": {
            "input": config.input_price,
            "cached": config.cached_price,
            "output": config.output_price,
            "date": config.price_date,
        },
    }
    return Result(
        intent.mode,
        answer,
        usage,
        audit,
        versions,
        f.selected,
        tools.comparison.changes if tools.comparison else [],
    )
