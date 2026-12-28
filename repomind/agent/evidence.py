from __future__ import annotations

import re
import secrets
from collections import defaultdict
from collections.abc import Callable, Iterable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from repomind.agent.assertions import consistent
from repomind.analysis.linker import Edge, Unknown
from repomind.analysis.parser import Symbol
from repomind.ingest.content import redact
from repomind.search.corpus import Corpus, Data
from repomind.search.lexicon import tokens
from repomind.telemetry import count, measured

type Status = Literal["answered", "partial", "insufficient_evidence", "needs_clarification"]
type Kind = Literal["fact", "inference", "proposal"]


class Claim(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=2000)
    kind: Kind
    evidence_ids: list[str] = Field(max_length=16)
    group: str | None = Field(default=None, max_length=120)
    origin: Literal["static"] | None = None


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Status
    claims: list[Claim] = Field(max_length=32)
    limitations: list[str] = Field(max_length=16)
    follow_up: str | None = None


class EvidenceBook:
    """The model may reference only ranges already shown in this particular run."""

    def __init__(
        self,
        target: Corpus,
        base: Corpus | None = None,
        *,
        count: Callable[[str], int] = tokens,
        limit: int = 10000,
    ):
        self.target = target
        self.base = base
        self.count = count
        self.limit = limit
        self.consumed = 0
        self.prefix = secrets.token_hex(3)
        self.records: dict[str, Data] = {}
        self.by_location: dict[tuple[str, str, int, int], str] = {}
        self.trimmed = False
        self.graph: Data | None = None
        self.diagram_only: set[str] = set()

    def add(
        self, c: Corpus, path: str, start: int, end: int, *, purpose: str = "source"
    ) -> str | None:
        if c is not self.target and c is not self.base:
            raise ValueError("Evidence outside this run")
        c.location(path, start, end)
        key = (c.id, path, start, end)
        if key in self.by_location:
            self.diagram_only.discard(self.by_location[key])
            return self.by_location[key]
        if end - start >= 120:
            end = start + 119
            key = (c.id, path, start, end)
            self.trimmed = True
            if key in self.by_location:
                return self.by_location[key]
        row = c.read(path, start, end)
        # Charge new source lines once. Overlapping ranges are transmitted as one block.
        prior: set[int] = set()
        for snap, source, lo, hi in self.by_location:
            if snap == c.id and source == path:
                prior.update(range(lo, hi + 1))
        cost = self.count(
            "".join(
                f"{n} {line}\n"
                for n, line in enumerate(row["text"].split("\n"), start)
                if n not in prior
            )
        )
        if self.consumed + cost > self.limit:
            self.trimmed = True
            return None
        self.consumed += cost
        eid = f"{self.prefix}-{len(self.records) + 1}"
        self.records[eid] = {
            **row,
            "id": eid,
            "side": "target" if c is self.target else "base",
            "purpose": purpose,
        }
        self.by_location[key] = eid
        return eid

    def from_location(self, loc: Data, *, purpose: str = "source") -> str | None:
        c = self.target if loc["snapshot_id"] == self.target.id else self.base
        if not c or loc["snapshot_id"] != c.id:
            raise ValueError("Wrong snapshot side")
        return self.add(c, loc["path"], loc["start_line"], loc["end_line"], purpose=purpose)

    def definition(self, c: Corpus, node: Symbol, *, body: bool = False) -> str | None:
        end = min(node.end_line, node.start_line + 119) if body else c.definition(node)["end_line"]
        return self.add(c, node.path, node.start_line, end, purpose="definition")

    def blocks(self) -> list[Data]:
        """Union intervals within a file. Never fill gaps between shown sources."""
        sources: dict[tuple[str, str], list[Data]] = defaultdict(list)
        for record in self.records.values():
            if record["id"] in self.diagram_only:
                continue
            sources[(record["side"], record["path"])].append(record)
        result: list[Data] = []
        for (side, path), entries in sources.items():
            current: Data = {}
            for item in sorted(entries, key=lambda r: r["start_line"]):
                start, end = item["start_line"], item["end_line"]
                if not current or start > current["end_line"] + 1:
                    current = {
                        "side": side,
                        "sha": item["sha"],
                        "path": path,
                        "start_line": start,
                        "end_line": start - 1,
                        "ranges": {},
                        "lines": [],
                    }
                    result.append(current)
                current["ranges"][item["id"]] = [start, end]
                for n, line in enumerate(item["text"].split("\n"), start):
                    if n > current["end_line"]:
                        current["lines"].append(f"{n} {line}")
                current["end_line"] = max(current["end_line"], end)
        return result

    def public(self, eid: str) -> Data:
        item = self.records[eid]
        c = self.target if item["side"] == "target" else self.base
        if not c or c.id != item["snapshot_id"]:
            raise ValueError("Invalid source side")
        return {
            "id": eid,
            "side": item["side"],
            **c.location(item["path"], item["start_line"], item["end_line"]),
        }

    def diagram(
        self,
        edges: Iterable[Edge],
        *,
        roots: Iterable[str] = (),
        unknown: Iterable[Unknown] = (),
        truncated: bool = False,
    ) -> None:
        c = self.target
        before = set(self.records)
        nodes: dict[str, Data] = {}
        accepted: dict[str, Data] = {}
        unresolved: list[Data] = []

        def include(key: str) -> bool:
            if key in nodes:
                return True
            if len(nodes) >= 25:
                return False
            node = c.node(key)
            source = self.definition(c, node)
            if not source:
                return False
            nodes[key] = {
                "id": key,
                "label": node.qualname,
                "kind": node.kind,
                "role": c.file(node.path).role,
                "evidence_ids": [source],
            }
            return True

        for root in roots:
            if not include(root):
                truncated = True
        for edge in edges:
            if edge not in c.outgoing.get(edge.source, []):
                raise ValueError("Edge does not belong to this snapshot")
            if len(accepted) >= 40 or not include(edge.source) or not include(edge.target):
                truncated = True
                continue
            ids = self.edge_sources(edge)
            if not ids:
                truncated = True
                continue
            if any(g.get("outer_omitted") for g in edge.guards):
                truncated = True
            accepted[edge.id] = {
                "id": edge.id,
                "source": edge.source,
                "target": edge.target,
                "type": edge.type,
                "resolution": edge.resolution,
                "method": edge.method,
                "evidence_ids": ids,
                "guards": edge.guards,
                "expression": edge.expression,
            }
        for ref in unknown:
            if ref not in c.unknown.get(ref.source, []):
                raise ValueError("Unknown reference outside snapshot")
            if len(unresolved) >= 12 or not include(ref.source):
                truncated = True
                continue
            eid = self.from_location(c.site(ref), purpose="unresolved")
            if eid:
                unresolved.append(
                    {
                        "source": ref.source,
                        "expression": ref.expression,
                        "reason": ref.reason,
                        "type": ref.type,
                        "evidence_ids": [eid],
                    }
                )
            else:
                truncated = True
        # A visual neighbor is not necessarily relevant to generation. Its own exact
        # evidence stays in the public graph without crowding out the question.
        self.diagram_only.update(self.records.keys() - before)
        self.graph = {
            "nodes": list(nodes.values()),
            "edges": list(accepted.values()),
            "unresolved": unresolved,
            "truncated": truncated,
            "snapshot_id": c.id,
            "sha": c.snapshot.sha,
        }

    def related_lines(self, ids: list[str], *, gap: int = 2, limit: int = 24) -> list[str]:
        """Cite nearby lines as a single readable block without joining remote conditions."""
        spans: list[tuple[int, int, list[str]]] = []
        rows = [self.records[key] for key in dict.fromkeys(ids)]
        if not rows or len({(row["side"], row["path"]) for row in rows}) > 1:
            return ids
        corpus = self.target if rows[0]["side"] == "target" else self.base
        if not corpus or any(key in self.diagram_only for key in ids):
            return ids
        for row in sorted(rows, key=lambda x: x["start_line"]):
            lo, hi = row["start_line"], row["end_line"]
            if spans:
                start, end, keys = spans[-1]
                if lo <= end + gap + 1 and max(hi, end) - start < limit:
                    spans[-1] = (start, max(hi, end), [*keys, row["id"]])
                    continue
            spans.append((lo, hi, [row["id"]]))
        result = []
        for first, last, keys in spans:
            if len(keys) == 1:
                result.extend(keys)
                continue
            combined = self.add(corpus, rows[0]["path"], first, last, purpose="flow")
            result.extend([combined] if combined else keys)
        return result

    def edge_sources(self, edge: Edge | Unknown) -> list[str]:
        """Cite remote guards separately without spending the budget on intervening lines."""
        site = self.target.site(edge)
        first = self.from_location(site, purpose="edge")
        if not first:
            return []
        result = [first]
        for guard in edge.guards:
            start, end = guard["line"], guard["end"]
            if site["start_line"] <= start <= end <= site["end_line"]:
                continue
            extra = self.add(self.target, edge.path, start, end, purpose="guard")
            if not extra:
                return []
            if extra not in result:
                result.append(extra)
        return result


_LINK = re.compile(r"""https?://(?!['"])|javascript:|data:text/|\]\(""", re.I)
_CALL = re.compile(
    r"\b(?:(?P<indirect>by (?:calling|invoking)|вызывая|вызвав)|"
    r"calls|invokes|вызыва(?:ет|ют)|переда[её]т управление)\s+"
    r"(?:(?:the )?(?:function|method|метод|функцию)\s+)?[\"'«\x60]*(?P<expression>[\w.]+)",
    re.I,
)
_SUBJECT = re.compile(r"([\w.]+)[\"'»\x60]*(?:\(\))?\s*$")
_LEADING_SUBJECT = re.compile(
    r"^\s*(?:the\s+)?(?:(?:method|function|метод|функция)\s+)?"
    r"[\x60\"'«]*((?:[^\W\d]\w*\.)*[^\W\d]\w*)[\x60\"'»]*(?:\(\))?\s+"
    r"[^,;!?]{1,140},?\s*$",
    re.I,
)
_ALWAYS = re.compile(r"\b(?:always|never|всегда|никогда)\b", re.I)


def _support(claim: Claim, book: EvidenceBook) -> Kind | None:
    if not claim.evidence_ids or any(
        key not in book.records or key in book.diagram_only for key in claim.evidence_ids
    ):
        return None
    if not claim.text.strip() or _LINK.search(claim.text) or redact(claim.text) != claim.text:
        return None
    if claim.kind == "proposal":
        return claim.kind
    if not consistent(claim.text, claim.evidence_ids, book):
        return None
    if claim.kind == "fact" and _ALWAYS.search(claim.text):
        return None
    result: Kind = claim.kind
    for match in _CALL.finditer(claim.text):
        expression = match["expression"].rstrip(".")
        name = expression.rsplit(".", 1)[-1]
        if name.casefold() in {
            "the",
            "a",
            "its",
            "метод",
            "функцию",
            "в",
            "экземпляр",
            "обработчик",
            "пользовательскую",
        }:
            continue
        if name.casefold() in {"to", "of"}:
            continue
        before = claim.text[: match.start()]
        if match["indirect"]:
            # "f does X by calling g" must show g inside f, even when both
            # the immediate caller and the outer entry point are in the citation.
            sentence = re.split(r"[.!?]\s+", before)[-1]
            subject = _LEADING_SUBJECT.match(sentence)
        else:
            subject = _SUBJECT.search(before)
        caller = subject[1].strip(".") if subject else ""
        evidence = _cites_call(book, claim.evidence_ids, expression, caller)
        if not evidence:
            return None
        if evidence == "inference":
            result = "inference"
    return result


def _cites_call(book: EvidenceBook, ids: list[str], expression: str, caller: str) -> Kind | None:
    """A definition, comment or quoted example alone does not establish a call."""
    name = expression.rsplit(".", 1)[-1]
    outcome: Kind | None = None
    shown: dict[tuple[str, str], set[int]] = defaultdict(set)
    for eid in ids:
        rec = book.records[eid]
        shown[rec["side"], rec["path"]].update(range(rec["start_line"], rec["end_line"] + 1))
    for (side, path), rows in shown.items():
        c = book.target if side == "target" else book.base
        if c is None:
            continue
        expected = (
            {n.id for n in c.resolve(caller) if n.kind in {"method", "function"}}
            if caller
            else set()
        )
        for owner in c.by_path[path]:
            if expected and owner.id not in expected:
                continue
            for edge in [*c.outgoing.get(owner.id, ()), *c.unknown.get(owner.id, ())]:
                if edge.type != "calls" or edge.expression.rsplit(".", 1)[-1] != name:
                    continue
                if not rows.issuperset(range(edge.start_line, edge.end_line + 1)):
                    continue
                if any(
                    g.get("outer_omitted") or not rows.issuperset(range(g["line"], g["end"] + 1))
                    for g in edge.guards
                ):
                    continue
                if isinstance(edge, Edge) and edge.resolution == "resolved":
                    if (
                        "." not in expression
                        or expression == edge.expression
                        or c.node(edge.target) in c.resolve(expression)
                    ):
                        return "fact"
                elif expression == edge.expression:
                    # The exact expression is present. It does not establish which
                    # implementation an injected receiver or callback will select.
                    outcome = "inference"
    return outcome


@measured("agent", "verify")
def verify(
    raw: Any,
    book: EvidenceBook,
    ru: bool,
    *,
    choices: list[Data] | None = None,
    notes: Iterable[str] = (),
) -> tuple[Data, list[str]]:
    """Structural check. Semantic correctness is scored independently during evaluation."""
    defects: list[str] = []
    try:
        draft = Draft.model_validate(raw)
    except ValidationError:
        defects.append("schema")
        draft = Draft(status="insufficient_evidence", claims=[], limitations=[])
        if isinstance(raw, dict) and isinstance(raw.get("claims"), list):
            for item in raw["claims"][:32]:
                try:
                    draft.claims.append(Claim.model_validate(item))
                except ValidationError:
                    continue
    claims = []
    used: dict[str, None] = {}
    conditional = False
    for i, claim in enumerate(draft.claims):
        support = _support(claim, book)
        if claim.origin or not support:
            defects.append(f"claim-{i + 1}")
            continue
        conditional |= support != claim.kind
        ids = list(dict.fromkeys(claim.evidence_ids))
        claims.append({**claim.model_dump(exclude_none=True), "kind": support, "evidence_ids": ids})
        used.update(dict.fromkeys(ids))
    limitations = [
        redact(entry[:1200])
        for entry in draft.limitations
        if entry.strip() and not _LINK.search(entry)
    ]
    limitations.extend(notes)
    if conditional:
        limitations.append(
            "Видно выражение вызова, но конкретная реализация зависит от объекта во время выполнения."
            if ru
            else "The call expression is visible, but its implementation depends on the runtime object."
        )
    if defects:
        limitations.append(
            "Утверждения без проверяемой опоры исключены."
            if ru
            else "Unsupported claims were excluded."
        )
    if book.trimmed:
        limitations.append(
            "Часть исходных строк не поместилась в контекст. Сузьте вопрос до одного перехода."
            if ru
            else "Some source lines exceeded the context limit. Narrow the question to one transition."
        )
    follow = draft.follow_up
    if follow and (_LINK.search(follow) or follow.strip().lower() in {"", "null", "none"}):
        follow = None
    status = draft.status
    if status == "needs_clarification" and not follow:
        defects.append("follow_up")
        status = "insufficient_evidence"
    if not claims and status not in {"needs_clarification", "insufficient_evidence"}:
        defects.append("no-claims")
        status = "insufficient_evidence"
    if claims and (defects or book.trimmed or status == "insufficient_evidence"):
        status = "partial"
    if status in {"partial", "insufficient_evidence"} and not limitations:
        defects.append("limitations")
        limitations.append(
            "Нужны дополнительные исходники или конфигурация."
            if ru
            else "More source code or configuration is needed."
        )
    if book.graph and claims:
        for section in ("nodes", "edges", "unresolved"):
            for element in book.graph[section]:
                used.update(dict.fromkeys(element["evidence_ids"]))
    result: Data = {
        "status": status,
        "claims": claims,
        "evidence": [book.public(eid) for eid in used],
        "limitations": list(dict.fromkeys(limitations)),
        "follow_up": redact(follow[:1000]) if follow else None,
    }
    if choices and status == "needs_clarification":
        result["choices"] = choices
    if book.graph and claims:
        result["graph"] = book.graph
        result["unresolved"] = book.graph["unresolved"]
    count(claims=len(claims), sources=len(used), defects=len(defects))
    return result, defects
