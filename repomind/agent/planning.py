from __future__ import annotations

import re

from repomind.agent.findings import Findings
from repomind.agent.impact import read_tests
from repomind.agent.observations import test_checks
from repomind.agent.statements import action_ranges
from repomind.analysis.conditions import guard_labels
from repomind.analysis.parser import Symbol
from repomind.search.corpus import Data
from repomind.search.graph import IMPACT
from repomind.search.lexicon import lexemes, query_terms


def _edit_sites(f: Findings, node: Symbol) -> list[tuple[str, list[str]]]:
    """Rank existing writes and guarded calls, keeping every condition with its statement."""
    words = set(query_terms(f.intent.question))
    words.difference_update(lexemes(node.name))
    scored: list[tuple[int, int, Data]] = []
    for action in node.meta.get("actions", ()):
        guards = action["guards"]
        op = action["text"]
        if action["kind"] not in {"assign", "call", "return", "yield"} or any(
            g.get("outer_omitted") for g in guards
        ):
            continue
        condition = " ".join(g["text"] for g in guards)
        score = 6 * len(words.intersection(lexemes(condition)))
        score += 4 * len(words.intersection(lexemes(op)))
        score += 3 * bool(
            re.search(r"\.(?:append|extend|insert|add|update|pop|write|send)\(|\] = |[+|-]=", op)
        )
        score += 3 * any(g["kind"] == "for" for g in guards)
        score += 2 * bool(guards)
        score += int(action["kind"] == "assign")
        scored.append((score, action["line"], action))
    top = sorted(scored, key=lambda x: (-x[0], x[1]))[:4]
    chosen: list[tuple[str, list[str]]] = []
    for _, _, action in sorted(top, key=lambda x: x[1]):
        spans = list(action_ranges(action))
        if any(end - start >= 120 for start, end in spans):
            continue
        keys = [f.book.add(f.c, node.path, a, b, purpose="integration") for a, b in spans]
        if any(key is None for key in keys):
            continue
        stmt = " → ".join([*guard_labels(action["guards"]), action["text"]])
        if len(stmt) > 250 or sum(len(keys_) for _, keys_ in chosen) + len(keys) > 16:
            continue
        f.hint(f"{node.name} | {stmt}", keys)
        chosen.append((stmt, [key for key in keys if key]))
    return chosen


def plan(f: Findings, node: Symbol) -> None:
    c = f.c
    f.tools.invoke("neighbors", node_id=node.id, direction="in", depth=1, types=list(IMPACT))
    tests = read_tests(f, node)
    goal = f.intent.question.strip()
    definition = f.cite(node, end=node.start_line + 99)
    label = f"{node.qualname} ({node.path})"
    callers = [
        e
        for e in c.incoming.get(node.id, ())
        if e.type == "calls" and c.file(e.path).role == "implementation"
    ]
    contract = node.signature or node.qualname
    params = node.meta.get("parameters", ())
    names = [p["name"] for p in params if p["kind"] in {"positional_only", "positional"}]
    sites_to_edit = _edit_sites(f, node)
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
    optional = bool(
        re.search(
            r"параметр|аргумент|сигнатур|флаг|необязательн|опциональн|parameter|argument|signature|optional|\bflag\b",
            goal,
            re.I,
        )
    )
    if optional:
        name = f" {requested}" if requested else ""
        preserve = ", ".join(names)
        existing = f.say(
            f"Сохраните порядок позиционных аргументов {preserve}. " if names else "",
            f"Keep the existing positional order of {preserve}. " if names else "",
        )
        proposal = f.say(
            f"В {node.path} добавьте в {node.name} необязательный параметр{name}, передаваемый только по имени. {existing}Сравните результат вызова без параметра до и после изменения.",
            f"Add an optional keyword-only parameter{name} to {node.name} in {node.path}. {existing}Compare calls without the new parameter before and after the edit.",
        )
        if any(p["kind"] == "kwargs" for p in params):
            f.limit(
                "Сигнатура принимает произвольные именованные аргументы. Проверьте, не перехватит ли новое имя один из аргументов, передаваемых дальше.",
                "The signature accepts arbitrary keyword arguments. Check whether a new name would capture a keyword previously forwarded to a caller-supplied function.",
            )
    else:
        proposal = f.say(
            f"Зафиксируйте текущее поведение {node.name} тестом. Реализуйте требование «{goal[:220]}» в {node.path} отдельной веткой. Проверьте прежний и новый сценарии на одинаковом входе.",
            f"Capture current {node.name} behavior in a test. Implement “{goal[:220]}” in a separate branch in {node.path}. Compare the old and new scenarios on the same input.",
        )
    f.add(proposal, [definition], kind="proposal", group=f.say("1. Изменение", "1. Change"))
    if sites_to_edit:
        detail = " · ".join(text for text, _ in sites_to_edit)
        f.add(
            f.say(
                f"Точки для проверки в {node.name} — {detail}. Сначала зафиксируйте результат этих операций для прежнего вызова. Меняйте только ветку, относящуюся к задаче.",
                f"Review these operations in {node.name} — {detail}. Capture their current outputs before changing the affected branch.",
            ),
            [key for _, ids in sites_to_edit for key in ids],
            kind="proposal",
            group=f.say("Участки кода", "Edit sites"),
        )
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
        checks = test_checks(c, selected)
        if checks:
            f.hint(f"Existing test {selected['label']} | " + " · ".join(checks), [anchor])
            sample = " · ".join(checks[:2])
            f.add(
                f.say(
                    f"В {where} сохраните проверку исходного поведения. Пример из теста — {sample}.",
                    f"In {where}, retain the existing checks. The current test includes {sample}.",
                ),
                [anchor],
                group=f.say("Исходный сценарий", "Baseline case"),
                kind="proposal",
                priority=2,
            )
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
