from __future__ import annotations

from repomind.agent.assertions import manager_order
from repomind.agent.findings import Findings
from repomind.agent.statements import source_order
from repomind.search.corpus import Corpus, Data
from repomind.search.lexicon import lexemes, query_terms
from repomind.search.retrieval import IDENTIFIER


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
                        managers = [
                            part for part in sequence if part.startswith(("with ", "async with "))
                        ]
                        pauses = [
                            part
                            for part in sequence
                            if part == "yield" or part.startswith("yield ")
                        ]
                        if len(managers) == 1 and pauses:
                            before = manager_order(f.book, [f.book.records[key]], pauses[0])
                            if before is not None:
                                position = "BEFORE" if before else "AFTER"
                                f.hint(f"{side}: enter {managers[0]} {position} {pauses[0]}", [key])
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
                    priority=3,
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
