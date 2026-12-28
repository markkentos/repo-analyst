from __future__ import annotations

import re
from collections.abc import Iterator

_WORD = re.compile(r"\w+", re.UNICODE)
_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|_+")
_TOKEN = re.compile(r"\w{1,8}|[^\s\w]")
_RU = re.compile("[а-яё]", re.IGNORECASE)
# A single deterministic bilingual expansion in the local baseline. Identifiers remain intact.
_GLOSSARY = {
    "аргумент": "args argument parse",
    "ядр": "core",
    "модул": "module",
    "консол": "terminal cli",
    "подтверж": "confirm confirmation",
    "истинност": "bool truth",
    "истинн": "true",
    "зависим": "dependency",
    "базов": "base",
    "контейнер": "container",
    "команд": "command cli",
    "строк": "line",
    "заголов": "headers header",
    "параметр": "parameter param",
    "обработчик": "handler view endpoint",
    "обработ": "process handle",
    "предварит": "preprocess before",
    "запрос": "request",
    "ответ": "response",
    "маршрут": "route dispatch",
    "пут": "path",
    "переход": "dispatch",
    "вход": "entry main",
    "клиент": "client",
    "ошиб": "error exception",
    "исключ": "exception raise",
    "отправ": "send",
    "готов": "prepare",
    "подгот": "prepare",
    "выбор": "select",
    "выбира": "select",
    "регист": "register add",
    "контекст": "context ctx",
    "поток": "stream",
    "сесси": "session",
    "пользовател": "user",
    "заказ": "order",
    "итог": "total",
    "сумм": "sum total",
    "цен": "price",
    "ключ": "key",
    "файл": "file",
    "тест": "test",
    "настрой": "settings config",
    "конфигурац": "config",
    "созда": "create make",
    "опци": "option",
    "разбор": "parse",
    "разбир": "parse",
    "перенаправ": "redirect",
    "аутентификац": "auth",
    "авторизац": "auth",
    "сохран": "save store",
    "загруз": "load",
    "провер": "check validate",
    "кэш": "cache",
    "кеш": "cache",
    "данны": "data",
    "токен": "token",
    "тип": "type",
    "имя": "name",
    "приложен": "app",
    "сериализ": "serialize dumps",
    "форматиров": "formatting formatter",
    "формат": "format formatting",
    "значен": "value",
    "флаг": "flag",
    "подпис": "sign",
    "декорат": "decorator decorators",
    "логир": "logging",
    "печат": "print echo",
    "времен": "time",
    "огранич": "limit",
    "помощ": "help",
    "справ": "help",
    "шаблон": "template",
    "безопас": "safe",
    "перемен": "variable env",
    "инициализ": "init",
    "выполн": "execute run invoke",
}
_STOP = frozenset(
    [
        "the",
        "a",
        "an",
        "as",
        "is",
        "by",
        "to",
        "for",
        "with",
        "do",
        "can",
        "show",
        "me",
        "in",
        "on",
        "where",
        "how",
        "what",
        "it",
        "its",
        "and",
        "this",
        "of",
        "does",
        "why",
        "which",
        "from",
        "when",
        "will",
        "be",
        "through",
        "i",
        "could",
        "my",
        "explain",
        "would",
        "should",
        "are",
        "did",
        "at",
        "if",
        "or",
        "there",
        "called",
        "call",
        "function",
        "functions",
        "method",
        "class",
        "def",
        "self",
        "это",
        "как",
        "из",
        "ли",
        "где",
        "на",
        "или",
        "при",
        "и",
        "в",
        "от",
        "с",
        "по",
        "к",
        "для",
        "мне",
        "что",
        "у",
        "можно",
        "чем",
        "будет",
        "если",
        "через",
        "про",
        "без",
        "во",
        "до",
        "за",
        "когда",
        "не",
        "всегда",
        "опиши",
        "какой",
        "какая",
        "какие",
        "покажи",
        "почему",
        "вызывает",
        "вызывается",
        "находится",
        "функцию",
        "функция",
        "класса",
        "метод",
        "методы",
        "классе",
        "проект",
        "коде",
        "изменится",
        "сделать",
        "объясни",
    ]
)


def russian(text: str) -> bool:
    return bool(_RU.search(text))


def tokens(text: str) -> int:
    """Token count of the feature encoder. Model-backed encoders use their own tokenizer."""
    return sum(1 for _ in _TOKEN.finditer(text))


def lexemes(text: str) -> Iterator[str]:
    for match in _WORD.finditer(text):
        word = match[0]
        if len(word) > 160:
            continue
        yield word.casefold()
        for part in _BOUNDARY.split(word):
            if part and part != word:
                yield part.casefold()


def query_terms(text: str, *, expand: bool = True) -> list[str]:
    ordered: dict[str, None] = {}
    for word in lexemes(text):
        if word in _STOP or word.isdecimal():
            continue
        if expand and russian(word):
            for stem, terms in _GLOSSARY.items():
                if word.startswith(stem):
                    for term in terms.split():
                        ordered[term] = None
                    break
        ordered[word] = None
    return list(ordered)[:48]
