from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from repomind.agent.documentation import cross_check
from repomind.agent.evidence import EvidenceBook, Kind
from repomind.agent.intent import Intent
from repomind.agent.statements import action_ranges, description, loop_return, select_operations
from repomind.agent.tools import Toolbox
from repomind.analysis.linker import Edge
from repomind.analysis.parser import Symbol
from repomind.search.corpus import Corpus, Data
from repomind.search.lexicon import query_terms
from repomind.search.retrieval import Search, exact_symbols


@dataclass(frozen=True)
class RoutineRead:
    """A direct question may need just the header, implementation and one call site."""

    header_end: int
    body_start: int | None = None


_RELATED_MATERIAL = re.compile(
    r"\b(?:docs?|documentation|examples?|tests?|callers|caller of|readme|docstrings?|usage|"
    r"документаци\w*|пример\w*|тест\w*|вызывающ\w*|докстринг\w*)\b",
    re.I,
)
_SINGLE_OPERATION = re.compile(
    r"^(?:what|which|when|how|where|(?:в |при |из )?како\w*|как|что|где|когда|куда|чем)\b",
    re.I,
)


def direct_operation(node: Symbol, question: str) -> bool:
    """Use only for an unambiguous routine already read through its last statement."""
    if not _SINGLE_OPERATION.match(question) or question.count("?") > 1:
        return False
    if re.search(
        r"\b(?:and|also|elsewhere|dependency|downstream|и|также|ещ[ёе]|зависим\w+)\b",
        question,
        re.I,
    ):
        return False
    name = ".".join(node.qualname.split(".")[-2:])
    return "." in name and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", question) is not None


def routine_read(f: Findings, node: Symbol, search: Search) -> RoutineRead | None:
    """Do not fill a focused answer with unrelated search neighbors or long doc examples."""
    if (
        f.intent.mode != "ask"
        or f.intent.history
        or node.kind not in {"function", "method"}
        or node.path.endswith(".pyi")
        or not node.meta.get("actions")
        or node.meta.get("actions_truncated")
        or _RELATED_MATERIAL.search(f.intent.question)
        or f.c.file(node.path).role != "implementation"
    ):
        return None
    if not f.intent.selected and not any(
        f.c.fragment_node(hit) == node for hit in search.fragments[:2]
    ):
        return None
    strong = set(search.audit.get("priority", {}).get("strong", []))
    if strong and node.id not in strong:
        return None
    if any(
        other.id in strong and other.name != node.name and other.kind in {"function", "method"}
        for other in exact_symbols(f.c, f.intent.question)
    ):
        return None
    blocks = node.meta.get("blocks", [])
    if node.doc and len(blocks) > 1 and blocks[1] - blocks[0] >= 10:
        end = f.c.definition(node)["end_line"]
        if blocks[1] > end + 1 and node.end_line - blocks[1] < 120:
            return RoutineRead(end, blocks[1])
    if node.end_line - node.start_line < 100:
        return RoutineRead(node.end_line)
    return None


@dataclass
class Findings:
    """A local extractive baseline, also used to choose sources before model synthesis."""

    intent: Intent
    tools: Toolbox
    claims: list[Data] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)
    choices: list[Data] = field(default_factory=list)
    question: str | None = None
    selected: str | None = None
    partial: bool = False
    complete_operation: bool = False
    extra: Data = field(default_factory=dict)
    hints: list[Data] = field(default_factory=list)
    highlights: list[tuple[int, Data]] = field(default_factory=list)
    contrasts: dict[str, tuple[str, str]] = field(default_factory=dict)

    @property
    def book(self) -> EvidenceBook:
        return self.tools.book

    @property
    def c(self) -> Corpus:
        return self.book.target

    def say(self, ru: str, en: str) -> str:
        return self.intent.say(ru, en)

    def limit(self, ru: str, en: str, *, partial: bool = False) -> None:
        self.limitations.append(self.say(ru, en))
        self.partial |= partial

    def hint(self, text: str, ids: Iterable[str | None]) -> None:
        """Attach a bounded navigation hint to visible lines, never to the public answer."""
        keys = list(dict.fromkeys(ids))
        if not keys or any(k not in self.book.records or k in self.book.diagram_only for k in keys):
            return
        if len(self.hints) >= 10 or len(text) > 500:
            return
        if sum(len(hint["text"]) for hint in self.hints) + len(text) > 1800:
            return
        self.hints.append({"text": text, "evidence_ids": keys})

    def add(
        self,
        text: str,
        ids: Iterable[str | None],
        *,
        group: str | None = None,
        kind: Kind = "fact",
        priority: int = 0,
    ) -> None:
        unique = list(dict.fromkeys(k for k in ids if k))
        if not unique:
            self.partial = True
            return
        claim = {"text": text, "kind": kind, "evidence_ids": unique[:16]}
        if group:
            claim["group"] = group
        self.claims.append(claim)
        if priority:
            self.highlights.append((priority, claim))

    def cite(self, node: Symbol, *, end: int | None = None) -> str | None:
        return self.book.add(
            self.c,
            node.path,
            node.start_line,
            min(node.end_line, end or node.start_line + 59),
            purpose="definition",
        )

    def site(self, edge: Edge) -> str | None:
        return self.book.from_location(self.c.site(edge), purpose=edge.type)

    def draft(self) -> Data:
        status = "partial" if self.partial else "answered"
        if self.question and not self.claims:
            status = "needs_clarification"
        elif not self.claims:
            status = "insufficient_evidence"
        return {
            "status": status,
            "claims": self.claims,
            "limitations": self.limitations,
            "follow_up": self.question,
        }

    def pick(self, search: Search) -> Symbol | None:
        if self.intent.selected:
            return self.c.node(self.intent.selected)
        explicit = exact_symbols(self.c, self.intent.question)
        prefers_flow = self.intent.mode == "trace"
        priority = search.audit.get("priority", {})
        strong = set(priority.get("strong", []))
        anchors = [
            s
            for s in explicit
            if (s.id in strong or not priority.get("semantic"))
            and (not prefers_flow or s.kind in {"function", "method"})
            and (self.c.file(s.path).role == "implementation" or priority.get("role") == "test")
        ]
        if anchors:
            if (
                search.fragments
                and (top := self.c.fragment_node(search.fragments[0]))
                and top in anchors
            ):
                return top
            return anchors[0]
        terms = set(query_terms(self.intent.question))
        candidates = []
        for rank, frag in enumerate(search.fragments[:16]):
            node = self.c.fragment_node(frag)
            if not node or node.kind in {"module", "file"}:
                continue
            if prefers_flow and node.kind not in {"function", "method"}:
                continue
            score = 12 / (rank + 3)
            if frag.role == "implementation":
                score += 3
            if self.intent.mode == "ask" and priority.get("semantic"):
                if node.kind == "function" and re.search(
                    r"\b(?:function|функци[яию])\b", self.intent.question, re.I
                ):
                    score += 2
                if "NotImplementedError" in frag.body:
                    score -= 1.5
                # Literal alternatives and numbers often distinguish a helper from its caller.
                for literal in re.findall(r"\b[a-zA-Z0-9]{2,}\b", self.intent.question):
                    if re.search(rf"['\"]{re.escape(literal)}['\"]", frag.body, re.I):
                        score += 1.3
            if prefers_flow:
                score += 2 * len(terms.intersection(node.name.lower().split("_")))
                if priority.get("semantic"):
                    position = search.audit["channels"]["vector"]
                    if frag.id in position[:3]:
                        score += 2.5
                if any(ref.reason == "dynamic_dispatch" for ref in self.c.unknown.get(node.id, ())):
                    score += 1.2
            if node.meta.get("overload"):
                score -= 5
            candidates.append((score, node))
        if candidates:
            return max(candidates, key=lambda pair: pair[0])[1]
        if explicit:
            return explicit[0]
        if search.fragments:
            return self.c.fragment_node(search.fragments[0])
        return None

    def add_context(self, search: Search, limit: int = 8, *, max_bytes: int = 6200) -> None:
        intervals: dict[str, list[tuple[int, int]]] = {}
        for item in self.book.records.values():
            if item["side"] == "target" and item["id"] not in self.book.diagram_only:
                intervals.setdefault(item["path"], []).append(
                    (item["start_line"], item["end_line"])
                )
        seen = set()
        size = sum(len("\n".join(b["lines"]).encode()) for b in self.book.blocks())
        for frag in search.fragments:
            if len(self.book.blocks()) >= limit or size >= max_bytes:
                break
            if frag.node_id and self.selected and frag.node_id != self.selected:
                selected = self.c.node(self.selected)
                other = self.c.node(frag.node_id)
                if other.name == selected.name and (
                    other.meta.get("overload")
                    or (self.intent.mode == "ask" and other.kind == selected.kind)
                ):
                    continue
            if frag.node_id and frag.node_id in seen:
                continue
            if any(
                lo <= frag.start_line <= hi and hi >= frag.end_line
                for lo, hi in intervals.get(frag.path, [])
            ):
                continue
            cost = len(frag.body.encode())
            if size and size + cost > max_bytes and frag.node_id != self.selected:
                continue
            if self.book.add(
                self.c,
                frag.path,
                frag.start_line,
                min(frag.start_line + 119, frag.end_line),
                purpose="search",
            ):
                size += cost
                seen.add(frag.node_id)
                intervals.setdefault(frag.path, []).append((frag.start_line, frag.end_line))


def ask(f: Findings, node: Symbol | None, search: Search, focus: RoutineRead | None = None) -> None:
    c = f.c
    if not node:
        if search.fragments:
            frag = search.fragments[0]
            text = frag.body.strip().split("\n")[0][:160]
            f.add(
                f.say(f"Совпадение в {frag.path} — «{text}».", f"Match in {frag.path} — “{text}”."),
                [
                    f.book.add(
                        c, frag.path, frag.start_line, min(frag.start_line + 24, frag.end_line)
                    )
                ],
            )
            f.limit(
                "Для этого фрагмента доступен текстовый поиск, без сведений о выполнении.",
                "Only text is indexed for this fragment. Execution is unknown.",
                partial=True,
            )
        return
    end = node.start_line + 99 if node.kind in {"method", "function"} else None
    definition = f.cite(node, end=focus.header_end if focus else end)
    label = node.signature or node.qualname
    f.add(
        f.say(
            f"{node.qualname} определён в {node.path}, строка {node.start_line}. Сигнатура — {label}.",
            f"{node.qualname} is defined in {node.path} at line {node.start_line}. Signature — {label}.",
        ),
        [definition],
        priority=1 if focus and focus.body_start else 0,
    )
    if node.path.endswith(".pyi"):
        f.limit(
            "Это описание интерфейса. Для проверки поведения требуется реализация.",
            "This is an interface stub. Its implementation is needed to verify behavior.",
            partial=True,
        )
        return
    if node.kind == "class":
        methods = [
            c.node(edge.target)
            for edge in c.outgoing[node.id]
            if edge.type == "contains" and c.node(edge.target).kind == "method"
        ]
        public = [m for m in methods if not m.name.startswith("_")][:5]
        if public:
            names = ", ".join(n.name for n in public)
            f.add(
                f.say(f"Среди методов класса — {names}.", f"The class exposes {names}."),
                [f.book.definition(c, n) for n in public],
            )
        return
    if node.kind == "variable":
        return
    cross_check(f, node, search)
    if node.kind == "module":
        public_names = [
            n for n in c.by_path[node.path] if n.parent_id == node.id and not n.name.startswith("_")
        ][:5]
        if public_names:
            names = ", ".join(n.name for n in public_names)
            f.add(
                f.say(f"В модуле объявлены {names}.", f"The module defines {names}."),
                [f.book.definition(c, n) for n in public_names],
            )
        return
    alternatives = re.search(r"\b(?:or|или|otherwise|иначе)\b", f.intent.question, re.I)
    limit = 2 if f.intent.short else 5 if alternatives else 3
    operations = select_operations(node, f.intent.question, limit=limit)
    for item in operations:
        ranges = list(action_ranges(item))
        if any(end - start >= 120 for start, end in ranges):
            continue
        ids = [f.book.add(c, node.path, start, end, purpose="operation") for start, end in ranges]
        if all(ids):
            high = (
                loop_return(item)
                or item["kind"] in {"continue", "break"}
                or (item["kind"] == "return" and not item["guards"] and len(operations) == 1)
            )
            message = description(item, f.intent.ru)
            if loop_return(item):
                message = f"{node.qualname} · {message}"
                ids = [f.book.definition(f.c, node), *ids]
            f.add(message, ids, priority=2 if high else 0)
            f.hint(f"{node.name} | {description(item, False)}", ids)
    if node.meta.get("actions_truncated"):
        f.limit(
            "В длинном определении разобрана только часть отдельных операций.",
            "The operation summary covers only part of this long definition.",
            partial=True,
        )
    callers = [
        edge
        for edge in c.incoming.get(node.id, ())
        if edge.type == "calls" and c.file(edge.path).role == "implementation"
    ]
    calls = [edge for edge in c.outgoing.get(node.id, ()) if edge.type == "calls"]
    if callers and not f.intent.short:
        edge = callers[0]
        name = c.node(edge.source).qualname
        f.add(
            f.say(
                f"Место использования — {name}, строка {edge.start_line}.",
                f"A call site is in {name}, line {edge.start_line}.",
            ),
            [f.site(edge)],
            kind="inference" if edge.resolution == "candidate" else "fact",
        )
    if calls and not f.intent.short and len(operations) < 2:
        names = ", ".join(dict.fromkeys(edge.expression for edge in calls[:4]))
        f.add(
            f.say(f"В теле есть обращения к {names}.", f"The body contains calls to {names}."),
            [f.site(e) for e in calls[:4]],
        )
    if calls or callers:
        f.book.diagram(
            [*callers[:2], *calls[:5]],
            roots=[node.id],
            truncated=len(calls) > 5 or len(callers) > 2,
        )
