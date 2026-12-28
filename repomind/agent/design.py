"""Propose changes and contrasting test inputs for unambiguous Python operations."""

from __future__ import annotations

import keyword
import re
from dataclasses import dataclass

from repomind.agent.intent import Intent
from repomind.analysis.parser import Symbol
from repomind.search.corpus import Data


@dataclass(frozen=True)
class Proposal:
    """A suggested contract, with a counterexample and the operations it would change."""

    option: str
    steps: str
    verify: str
    risk: str
    sites: tuple[Data, ...]


def allows_parameter(goal: str) -> bool:
    return not re.search(
        r"(?i)without (?:changing (?:the )?signature|(?:a )?(?:new )?(?:parameter|argument))|"
        r"без изменения сигнатуры|без (?:нов\w+ )?(?:параметр|аргумент)",
        goal,
    )


def requested_parameter(goal: str) -> str | None:
    match = re.search(
        r"(?:параметр\w*|аргумент\w*|флаг\w*|parameter|argument|flag)\s+(?:(?:named|called|с именем)\s+)?"
        r"[\x60'\"]?([a-zA-Z_][a-zA-Z0-9_]*)\b",
        goal,
        re.I,
    )
    if (
        not match
        or match[1].casefold()
        in {
            "to",
            "in",
            "on",
            "for",
            "with",
            "and",
            "that",
            "which",
            "of",
            "a",
            "an",
        }
        or keyword.iskeyword(match[1])
    ):
        return None
    return match[1]


def _unique(intent: Intent, actions: list[Data], name: str | None) -> Proposal | None:
    candidates = []
    for action in actions:
        insertion = re.fullmatch(r"([\w.]+)\.append\((\w+|\(\w+(?:, \w+){1,5}\))\)", action["text"])
        if action["kind"] == "call" and insertion:
            candidates.append((action, insertion[1], insertion[2]))
    if len(candidates) != 1:
        return None
    op, collection, value = candidates[0]
    flag = name or "deduplicate"
    condition = f"if not {flag} or {value} not in {collection}"
    contrast = (
        intent.say(
            f"По очереди меняйте одно поле {value}. Обе записи должны сохраниться.",
            f"Vary one field of {value} at a time. Both entries must survive.",
        )
        if "," in value
        else intent.say(
            "Два разных значения должны сохраниться в исходном порядке.",
            "Two different values should keep their original order.",
        )
    )
    return Proposal(
        f"{flag}=False",
        intent.say(
            f"Считайте совпадением равенство всего значения {value}. Перед {op['text']} поставьте условие {condition}. При выключенном флаге сохраните каждое добавление.",
            f"Compare the whole value {value}. Guard {op['text']} with {condition}. Keep every insertion when the option is off.",
        ),
        intent.say(
            f"Дважды добавьте одинаковое {value} в пустую коллекцию. Без флага ожидаются две записи, при {flag}=True одна. {contrast}",
            f"Insert the same {value} twice into an empty collection. Expect two entries by default and one with {flag}=True. {contrast}",
        ),
        intent.say(
            "Проверьте стоимость поиска в коллекции и решите, какие последующие действия нужны при пропуске записи.",
            "Check membership lookup cost and decide which subsequent effects should run for a skipped entry.",
        ),
        (op,),
    )


def _short_circuit(intent: Intent, actions: list[Data], name: str | None) -> Proposal | None:
    candidates = []
    for i, action in enumerate(actions):
        # A non-None callback value replaces an accumulator. The loop may continue.
        copy = re.fullmatch(r"(\w+) = (\w+)", action["text"])
        guards = action["guards"]
        if not copy or not i or len(guards) < 2:
            continue
        dest, result = copy[1], copy[2]
        if guards[-2]["kind"] != "for" or guards[-1]["kind"] != "if":
            continue
        if guards[-1]["text"] != f"{result} is not None":
            continue
        produced = actions[i - 1]
        if produced["guards"] != guards[:-1] or not re.match(
            rf"{re.escape(result)} = (?:await )?[\w.]+\(", produced["text"]
        ):
            continue
        returned = actions[i + 1 :]
        if len(returned) != 1 or returned[0]["text"] != f"return {dest}" or returned[0]["guards"]:
            continue
        candidates.append((produced, action, returned[0], result))
    if len(candidates) != 1:
        return None
    before, copy_op, after, local = candidates[0]
    flag = name or "stop_after_first"
    return Proposal(
        f"{flag}=False",
        intent.say(
            f"В ветке {local} is not None сразу после {copy_op['text']} добавьте if {flag} с break. При None пропускайте замену. Без флага продолжайте цикл до конца.",
            f"Inside {local} is not None, insert if {flag} with break immediately after {copy_op['text']}. Skip replacement on None. With the default, keep processing later items.",
        ),
        intent.say(
            f"Задайте три обработчика, возвращающие None, A и B. Без флага ожидается B. При {flag}=True ожидается A, последний обработчик не вызван. Если все вернули None, остаётся входное значение.",
            f"Use three callbacks returning None, A and B. Expect B by default. With {flag}=True expect A and no call to the last callback. With only None results, keep the input value.",
        ),
        intent.say(
            "Проверьте ноль как допустимую замену. При раннем выходе могут не произойти побочные действия следующих обработчиков.",
            "Include zero as a valid replacement. Early exit can skip side effects of later callbacks.",
        ),
        (before, copy_op, after),
    )


def _suffix(intent: Intent, actions: list[Data], name: str | None) -> Proposal | None:
    # Paired augmented assignments under the two sides of the very same type check.
    parts = []
    for op in actions:
        match = re.fullmatch(r"(\w+) \+= (b?)('(?:\\.|[^'\\]){1,24}')", op["text"])
        if match and len(op["guards"]) >= 2:
            parts.append((op, match[1], match[2], match[3]))
    if len(parts) != 2:
        return None
    text, binary = sorted(parts, key=lambda x: x[2])
    if text[1] != binary[1] or text[2] or binary[2] != "b" or text[3] != binary[3]:
        return None
    a, b = text[0]["guards"], binary[0]["guards"]
    value = text[1]
    if (
        a[:-1] != b[:-1]
        or a[-2]["kind"] != "if"
        or not a[-2]["text"].isidentifier()
        or {a[-1]["kind"], b[-1]["kind"]} != {"if", "else"}
        or a[-1]["line"] != b[-1]["line"]
        or a[-1]["text"] not in {f"isinstance({value}, str)", f"isinstance({value}, bytes)"}
    ):
        return None
    switch = str(a[-2]["text"])
    option = name or "suffix"
    mark = "|" if text[3] != "'|'" else "#"
    return Proposal(
        f"{option}=None",
        intent.say(
            f"Оставьте внешний if {switch}. При {switch}=False игнорируйте {option}. Внутри ветки None сохраняет {text[3]} для str и b{text[3]} для bytes. Иначе добавляйте окончание того же типа вместо литерала.",
            f"Keep the outer if {switch}. Ignore {option} when {switch}=False. Inside the branch None keeps {text[3]} for str and b{text[3]} for bytes. Otherwise append a same-type suffix in place of the literal.",
        ),
        intent.say(
            f"Проверьте 'x' с {option}='{mark}' → 'x{mark}' и b'x' с {option}=b'{mark}' → b'x{mark}'. При {switch}=False ожидаются 'x' и b'x'. Без параметра нужны прежние окончания.",
            f"Check 'x' with {option}='{mark}' → 'x{mark}' and b'x' with {option}=b'{mark}' → b'x{mark}'. Expect 'x' and b'x' with {switch}=False. Omitting the option keeps the old endings.",
        ),
        intent.say(
            "Различайте пустое окончание и None. Предлагается TypeError при смешивании текста и байтов. Проверьте пустой байтовый ввод отдельно.",
            "Distinguish an empty suffix from None. Consider TypeError on mixed text and bytes. Test empty byte input separately.",
        ),
        (text[0], binary[0]),
    )


def suggest(intent: Intent, node: Symbol, name: str | None) -> Proposal | None:
    """Both the requested behavior and one unambiguous transformation must match."""
    request = intent.question
    if node.meta.get("actions_truncated") or not allows_parameter(request):
        return None
    actions: list[Data] = node.meta.get("actions", [])
    matches = [
        rule
        for keywords, rule in [
            (
                r"deduplicat|de-duplicat|(?:remove|suppress|skip|prevent|ignore|avoid) (?:exact )?duplicates?|"
                r"уникальн|дедуплик|подавлен\w* повтор|(?:убр|удал|пропуск)\w* (?:повтор|дубл)",
                _unique,
            ),
            (
                r"(?:stop|exit|break|return|quit|finish|halt).{0,35}\bfirst\b|"
                r"(?:выход|останов|заверш|прерв|прерыв).{0,40}перв",
                _short_circuit,
            ),
            (
                r"\bsuffix\b|terminator|line ending|instead of (?:a )?newline|"
                r"окончани\w* строк|суффикс|конец строки|вместо перевода строки",
                _suffix,
            ),
        ]
        if re.search(keywords, request, re.I)
    ]
    if len(matches) != 1:
        return None
    proposal = matches[0](intent, actions, name)
    if not proposal or any(g.get("outer_omitted") for op in proposal.sites for g in op["guards"]):
        return None
    option = proposal.option.partition("=")[0]
    params = {p["name"] for p in node.meta.get("parameters", ())}
    if option in params or any(
        re.match(rf"{re.escape(option)}\s*(?:=|:)", op["text"]) for op in actions
    ):
        return None
    if matches[0] is _short_circuit:
        target = proposal.sites[-1]["text"].removeprefix("return ")
        if target not in params or any(
            re.match(rf"{re.escape(target)}\s*(?:=|:)", op["text"]) for op in actions[:-2]
        ):
            return None
    if matches[0] is _suffix and proposal.sites[0]["guards"][-2]["text"] not in params:
        return None
    return proposal
