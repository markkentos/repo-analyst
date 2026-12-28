"""Directed comparison of indexed trees, independent of GitHub Compare pagination."""

from __future__ import annotations

import difflib
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePosixPath

from repomind.analysis.parser import Symbol
from repomind.errors import Problem
from repomind.ingest.paths import in_scope
from repomind.search.corpus import Corpus, Data
from repomind.search.graph import related_tests
from repomind.store.blobs import read_lines


@dataclass
class Comparison:
    summary: Data
    changes: list[Data]


def common_scope(first: str, second: str) -> str | None:
    if first == second or not first or second.startswith(first + "/"):
        return second
    if not second or first.startswith(second + "/"):
        return first
    return None


def _version(c: Corpus) -> Data:
    return {"snapshot_id": c.id, "sha": c.snapshot.sha, "scope": c.snapshot.scope or None}


def _similarity(left: list[str], right: list[str]) -> float:
    # Only use bounded samples for rename hints. Actual changes use full file hashes.
    if left == right:
        return 1.0
    return difflib.SequenceMatcher(None, left[:250], right[:250]).ratio()


def _moves(
    base: Corpus, target: Corpus, removed: set[str], added: set[str]
) -> tuple[dict[str, tuple[str, float]], dict[str, list[str]], bool]:
    same: dict[str, list[str]] = defaultdict(list)
    for path in sorted(added):
        same[target.file(path).digest].append(path)
    matches: dict[str, list[tuple[str, float]]] = defaultdict(list)
    reverse: Counter[str] = Counter()
    limited = len(added) * len(removed) > 1024
    for old in sorted(removed):
        source = base.file(old)
        possible = same.get(source.digest, [])
        if possible:
            matches[old] = [(path, 1.0) for path in possible]
        elif not limited:
            old_rows = read_lines(base.store, source)
            for new in sorted(added):
                other = target.file(new)
                if (
                    source.language != other.language
                    or min(source.line_count, other.line_count) < 3
                ):
                    continue
                if (
                    min(source.line_count, other.line_count)
                    / max(source.line_count, other.line_count)
                    < 0.6
                ):
                    continue
                score = _similarity(old_rows, read_lines(target.store, other))
                if score >= 0.76:
                    matches[old].append((new, score))
        reverse.update(name for name, _ in matches[old])
    linked = {}
    ambiguous = {}
    for path, options in matches.items():
        if len(options) == 1 and reverse[options[0][0]] == 1:
            linked[path] = options[0]
        elif options:
            ambiguous[path] = [p for p, _ in options[:10]]
    return linked, ambiguous, limited


def _diff_rows(
    before: list[str], after: list[str], budget: int
) -> tuple[list[Data], bool, list[int], list[int]]:
    if before == after:
        return [], False, [], []
    if len(before) + len(after) > 40000:
        return [], True, [], []
    changes: list[Data] = []
    old_lines: list[int] = []
    new_lines: list[int] = []
    clipped = False
    for block, group in enumerate(
        difflib.SequenceMatcher(None, before, after).get_grouped_opcodes(n=3)
    ):
        for tag, i, j, k, lend in group:
            if tag != "equal":
                old_lines.extend(range(i + 1, min(i + 120, j) + 1))
                new_lines.extend(range(k + 1, min(k + 120, lend) + 1))
            for side, start, end, rows in [("base", i, j, before), ("target", k, lend, after)]:
                if tag == "equal" and side == "target":
                    continue
                for index in range(start, end):
                    if len(changes) >= 200 or budget <= 0:
                        return changes, True, old_lines, new_lines
                    row = rows[index]
                    if len(row) > 1024:
                        clipped = True
                    line = row[:1024]
                    budget -= len(line.encode())
                    changes.append(
                        {
                            "block": block,
                            "type": "context"
                            if tag == "equal"
                            else ("delete" if side == "base" else "add"),
                            "base_line": index + 1 if side == "base" else None,
                            "target_line": k + index - i + 1
                            if tag == "equal"
                            else index + 1
                            if side == "target"
                            else None,
                            "text": line,
                        }
                    )
    return changes, clipped, old_lines, new_lines


def _symbol_info(c: Corpus, node: Symbol) -> Data:
    return {
        **c.definition(node),
        "parameters": node.meta.get("parameters", []),
        "raises": [entry for entry in node.meta.get("control", []) if entry["kind"] == "raise"],
        "decorators": node.decorators,
    }


def _symbols(
    base: Corpus,
    target: Corpus,
    old: str | None,
    new: str | None,
    before: list[str],
    after: list[str],
) -> tuple[list[Data], bool]:
    def group(c: Corpus, path: str | None) -> dict[tuple[str, str], list[Symbol]]:
        result: dict[tuple[str, str], list[Symbol]] = defaultdict(list)
        if path:
            nodes = c.by_path[path]
            module = next((n.qualname + "." for n in nodes if n.kind == "module"), "")
            for node in nodes:
                if node.kind in {"function", "method", "class"}:
                    result[node.qualname.removeprefix(module), node.kind].append(node)
        return result

    left, right = group(base, old), group(target, new)
    symbols: list[Data] = []
    for key in sorted(left.keys() | right.keys()):
        lnodes, rnodes = left.get(key, []), right.get(key, [])
        for i in range(max(len(lnodes), len(rnodes))):
            a = lnodes[i] if i < len(lnodes) else None
            b = rnodes[i] if i < len(rnodes) else None
            if (
                a
                and b
                and before[a.start_line - 1 : a.end_line] == after[b.start_line - 1 : b.end_line]
                and old == new
            ):
                continue
            if len(symbols) >= 80:
                return symbols, True
            previous = _symbol_info(base, a) if a else None
            current = _symbol_info(target, b) if b else None
            fields = [
                name
                for name in ("signature", "parameters", "decorators", "raises")
                if previous and current and previous[name] != current[name]
            ]
            if (
                "raises" in fields
                and previous
                and current
                and [v["text"] for v in previous["raises"]]
                == [v["text"] for v in current["raises"]]
            ):
                fields.remove("raises")
            status = "added" if a is None else "deleted" if b is None else "modified"
            row: Data = {
                "name": key[0],
                "kind": key[1],
                "status": status,
                "base": previous,
                "target": current,
                "changed_fields": fields,
                "ambiguous": len(lnodes) > 1 or len(rnodes) > 1,
                "potentially_breaking": bool(
                    a and (not b or fields or old != new) and not a.name.startswith("_")
                ),
                "tests": [],
            }
            if len(symbols) < 12:
                if a:
                    row["tests"].extend(related_tests(base, a, 2))
                if b:
                    row["tests"].extend(related_tests(target, b, 2))
            symbols.append(row)
    symbols.sort(key=lambda s: (not s["potentially_breaking"], s["kind"] == "class", s["name"]))
    return symbols, False


def _anchor(c: Corpus, path: str | None, numbers: list[int]) -> Data | None:
    if not path:
        return None
    length = c.file(path).line_count
    if not length:
        return None
    if not numbers:
        return c.location(path, 1, min(8, length))
    start = max(numbers[0] - 2, 1)
    return c.location(path, start, min(start + 119, length, numbers[-1] + 2))


def compare(base: Corpus, target: Corpus, check: Callable[[], None] | None = None) -> Comparison:
    if base.repo.external_id != target.repo.external_id:
        raise Problem("INCOMPATIBLE_REPOSITORIES", "Выберите две версии одного проекта.", 409)
    scope = common_scope(base.snapshot.scope, target.snapshot.scope)
    coverage_a = base.snapshot.manifest["coverage"]
    coverage_b = target.snapshot.manifest["coverage"]
    limits = []
    same = base.snapshot.sha == target.snapshot.sha and base.snapshot.scope == target.snapshot.scope
    if base.snapshot.scope != target.snapshot.scope:
        limits.append("SCOPE_DIFFERENCE")
    if scope is None:
        limits.append("NO_COMMON_SCOPE")
    if not coverage_a["tree_complete"] or not coverage_b["tree_complete"]:
        limits.append("TREE_INCOMPLETE")
    if coverage_a["errors"] or coverage_b["errors"]:
        limits.append("FILES_SKIPPED")
    summary: Data = {
        "base": _version(base),
        "target": _version(target),
        "common_scope": scope,
        "tree_complete": coverage_a["tree_complete"] and coverage_b["tree_complete"],
        "identical": same,
        "limitations": limits,
        "incomplete": bool(limits),
        "counts": {},
        "total": 0,
    }
    if same or scope is None:
        return Comparison(summary, [])
    left = {p for p in base.files if in_scope(p, scope)}
    right = {p for p in target.files if in_scope(p, scope)}
    skipped_a = {s["path"] for s in coverage_a["skips"]}
    skipped_b = {s["path"] for s in coverage_b["skips"]}
    summary["scope_absence_verified"] = bool(
        scope
        and left
        and not right
        and coverage_b["tree_complete"]
        and not any(in_scope(p, scope) for p in skipped_b)
    )
    withheld = (skipped_b & (left - right)) | (skipped_a & (right - left))
    removed = left - right - withheld
    added = right - left - withheld
    if not coverage_b["tree_complete"]:
        withheld.update(removed)
        removed = set()
    if not coverage_a["tree_complete"]:
        withheld.update(added)
        added = set()
    if withheld:
        limits.append("UNVERIFIED_PATHS")
    moved, ambiguous, limited = _moves(base, target, removed, added)
    if limited:
        limits.append("RENAME_SCAN_LIMIT")
    changes = []
    budget = 4 * 1024 * 1024
    pairs: list[tuple[str | None, str | None, str]] = [
        (path, path, "modified")
        for path in left & right
        if base.file(path).digest != target.file(path).digest
    ]
    for previous_path in removed:
        if previous_path in moved:
            renamed = moved[previous_path][0]
            status = (
                "renamed"
                if PurePosixPath(previous_path).parent == PurePosixPath(renamed).parent
                else "moved"
            )
            pairs.append((previous_path, renamed, status))
        else:
            pairs.append((previous_path, None, "deleted"))
    pairs.extend((None, new, "added") for new in added - {pair[0] for pair in moved.values()})
    pairs.extend(
        (path if path in left else None, path if path in right else None, "unverified")
        for path in withheld
    )
    for index, (old, new, status) in enumerate(
        sorted(pairs, key=lambda pair: pair[1] or pair[0] or "")
    ):
        if check and index % 20 == 0:
            check()
        before = read_lines(base.store, base.file(old)) if old else []
        after = read_lines(target.store, target.file(new)) if new else []
        role = target.file(new).role if new else base.file(old or "").role
        rows: list[Data]
        nums_a: list[int]
        nums_b: list[int]
        symbols: list[Data]
        if status == "unverified":
            rows, cut, nums_a, nums_b, symbols, cut_symbols = [], True, [], [], [], False
        else:
            rows, cut, nums_a, nums_b = _diff_rows(before, after, budget)
            symbols, cut_symbols = _symbols(base, target, old, new, before, after)
        budget -= sum(len(r["text"].encode()) for r in rows)
        category = "implementation"
        if role in {"test", "documentation", "example", "configuration"}:
            category = role
        elif status in {"deleted", "renamed", "moved"} or any(
            s["potentially_breaking"] for s in symbols
        ):
            category = "compatibility"
        truncated = cut or cut_symbols
        if truncated and status != "unverified" and "DIFF_TRUNCATED" not in limits:
            limits.append("DIFF_TRUNCATED")
        changes.append(
            {
                "path": new or old,
                "old_path": old,
                "status": status,
                "category": category,
                "base": _anchor(base, old, nums_a),
                "target": _anchor(target, new, nums_b),
                "hypothesis": status in {"renamed", "moved"} or old in ambiguous,
                "similarity": moved[old][1] if old and old in moved else None,
                "possible_targets": ambiguous.get(old or "", []),
                "lines": rows,
                "symbols": symbols,
                "truncated": truncated,
            }
        )
    summary.update(
        total=len(changes),
        counts=dict(Counter(row["status"] for row in changes)),
        incomplete=bool(limits),
        categories=dict(Counter(row["category"] for row in changes)),
    )
    return Comparison(summary, changes)
