from __future__ import annotations

import re
from dataclasses import dataclass

from repomind.analysis.parser import Symbol
from repomind.search.corpus import Corpus, Data
from repomind.search.lexicon import query_terms, russian
from repomind.search.retrieval import PATH, Search, exact_symbols, explicit_names

MODES = ("auto", "ask", "trace", "impact", "compare", "plan")
_FOLLOW = re.compile(
    r"(?i)\b(?:it|that|this|those|these|again|same|instead|above|there|its|them|shorter|"
    r"также|тоже|то же|кратко|короче|ещ[её]|только|выше|это|него|не[её]|е[её]|его|их|он[аи]?|теперь|тогда|там)\b"
)
_HISTORY = re.compile(
    r"(?i)когда (?:появ|измен|добав)|истори[июя]|какой коммит|when (?:did|was)|commit history|first (?:introduced|added)"
)
_UNAVAILABLE = re.compile(
    r"(?i)(?:мо[её]м приложении|моего сайта|на боевом|в продакш|на проде|my (?:server|deployment|app|production)|"
    r"in production|on my machine|runtime (?:value|configuration)|actual (?:host|port)|"
    r"како[ей] (?:значение|порт|ключ).*сейчас|which discussion|why did the authors|какого обсуждения|почему автор|"
    r"конкретн\w* (?:пользовател|сайт)|при последнем запуске|вчера в |"
    r"(?:our|my) (?:private |internal )?(?:deployment|instance|environment|logs|configuration|machine)|"
    r"(?:last|yesterday.s) (?:run|deployment|session)|на мо[её]м (?:сервере|компьютере)|"
    r"в нашей (?:среде|компании|инфраструктуре)|на нашем сервере|реальн\w* значени\w* в среде)"
)
_TESTED = re.compile(
    r"(?i)(?:какие|какой).*тест.*(?:запуска|выполня|прош)|(?:did you|have you|were|which).*tests?.*(?:run|execut|pass)|did you run"
)
_ARCHITECTURE = re.compile(
    r"(?i)архитектур|карта проект|основные модули|точки входа|architecture|overview|entry points|module boundaries|how is .* organized"
)
_ROUTES = {
    "plan": r"план\b|предложи|как (?:добавить|реализовать|внедрить|поддержать)|\bplan\b|how (?:to|can (?:i|we)|should (?:i|we)) (?:add|implement)|propose",
    "compare": r"сравн|что изменилось|разниц\w* между|отличи\w* верс|\bcompare\b|\bdiff\b|what changed|between versions",
    "impact": (
        r"затрон|влиян|кого косн|кто (?:его |е[её] |их )?(?:вызыва|использу)|"
        r"где (?:он[аи]? |его |е[её] |их )?(?:вызыва|использу)|что сломает|последств|"
        r"прид[её]тся перепис|affected|impact|(?:who|what) (?:calls|invokes|uses)\b|"
        r"callers|dependents|what (?:would |will )?break|need to (?:change|rewrite)"
    ),
    "trace": r"цепоч|путь .*?(?:вызов|запрос|команд)|как (?:входящий |http-)?(?:запрос|команда)|попадает|доходит|всегда ли|ветв|переходы|прослед|trace|call path|call chain|control flow|how (?:is|does).*?(?:request|command|route|reach|dispatch)",
}


@dataclass(slots=True)
class Intent:
    question: str
    mode: str
    ru: bool
    selected: str | None = None
    follow_up: bool = False
    history: bool = False
    unavailable: bool = False
    tested: bool = False
    architecture: bool = False
    short: bool = False
    branches: bool = False

    def say(self, ru: str, en: str) -> str:
        return ru if self.ru else en


def _new_subject(c: Corpus, question: str, previous: str | None) -> bool:
    """Distinguish a new named subject from a reference to the previous selection."""
    paths = set(PATH.findall(question))
    if paths and previous in c.nodes and c.nodes[previous].path not in paths:
        return True
    names = explicit_names(c, question)
    if not names or previous in names:
        return False
    for symbol in exact_symbols(c, question):
        if _FOLLOW.fullmatch(symbol.name) or symbol.kind in {"module", "file", "variable"}:
            continue
        if names.get(symbol.id, 0) >= 2 or re.search(
            r"\b(?:теперь|вместо|now|instead)\b", question, re.I
        ):
            return True
    return False


def route(
    question: str,
    mode: str,
    *,
    selected: str | None = None,
    history: list[Data] | None = None,
    corpus: Corpus | None = None,
) -> Intent:
    last = history[-1] if history else {}
    ru = russian(question)
    if re.search(r"по-английски|на английском|in english", question, re.I):
        ru = False
    if re.search(r"на русском|in russian", question, re.I):
        ru = True
    linked = bool(last and _FOLLOW.search(question))
    if (
        linked
        and not selected
        and corpus
        and _new_subject(corpus, question, last.get("selected_node_id"))
    ):
        linked = False
    if mode == "auto":
        mode = next(
            (key for key, pattern in _ROUTES.items() if re.search(pattern, question, re.I)), "ask"
        )
        if (
            mode == "compare"
            and re.search(
                r"\b(?:docs?|readme|documentation|docstring|документаци\w*)\b", question, re.I
            )
            and re.search(
                r"\b(?:implementation|code|signature|реализаци\w*|код\w*|сигнатур\w*)\b",
                question,
                re.I,
            )
            and not re.search(
                r"\b(?:diff|commits?|versions?|revisions?|верс\w*|коммит\w*|снимк\w*)\b",
                question,
                re.I,
            )
        ):
            mode = "ask"
        if linked and mode == "ask" and last.get("mode") in {"ask", "trace", "plan", "impact"}:
            mode = last["mode"]
    if linked and not selected:
        selected = last.get("selected_node_id")
    return Intent(
        question,
        mode,
        ru,
        selected,
        linked,
        bool(_HISTORY.search(question)),
        bool(_UNAVAILABLE.search(question))
        and not re.search(
            r"(?i)^(?:how (?:can|should|do) (?:i|we)|как (?:мне |нам )?(?:задать|выбрать|использовать|настроить))\b",
            question,
        ),
        bool(_TESTED.search(question)),
        bool(_ARCHITECTURE.search(question)),
        bool(re.search(r"т[рp][её]х предлож|three sentences|3 sentences|кратко", question, re.I)),
        bool(
            re.search(
                r"только (?:переходы|условия|ветв)|only (?:branches|conditions)", question, re.I
            )
        ),
    )


def ambiguous(c: Corpus, intent: Intent, search: Search | None = None) -> list[Symbol]:
    if intent.selected:
        return []
    symbols = exact_symbols(c, intent.question)
    paths = set(PATH.findall(intent.question))
    if paths:
        symbols = [s for s in symbols if s.path in paths]
    if len(symbols) < 2:
        return []
    first = symbols[0]
    equivalents = [
        s
        for s in symbols
        if s.name == first.name
        and s.kind == first.kind
        and c.file(s.path).role == c.file(first.path).role
    ]
    classes = {s.qualname.rsplit(".", 2)[-2] for s in equivalents if "." in s.qualname}
    if any(
        re.search(rf"\b{re.escape(owner)}\.{re.escape(first.name)}\b", intent.question)
        for owner in classes
    ):
        return []
    if len(equivalents) > 1 and search and len(query_terms(intent.question, expand=False)) >= 3:
        # A question about behavior can disambiguate homonyms. Only accept agreement
        # between the top semantic hit and the exact implementation in the final ranking.
        ids = {n.id for n in equivalents}
        vector = search.audit["channels"].get("vector", [])
        if (
            vector
            and c.db.settings.encoder == "qwen"
            and search.fragments
            and search.fragments[0].node_id in ids
            and c.fragments[vector[0]].node_id == search.fragments[0].node_id
        ):
            return []
    return equivalents[:10] if len(equivalents) > 1 else []
