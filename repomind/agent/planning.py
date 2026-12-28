from __future__ import annotations

import re

from repomind.agent.findings import Findings
from repomind.agent.impact import read_tests
from repomind.analysis.parser import Symbol
from repomind.search.graph import IMPACT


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
