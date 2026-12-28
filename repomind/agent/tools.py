from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from repomind.agent.evidence import EvidenceBook
from repomind.errors import Problem, not_found
from repomind.ingest.github import GitHub, Project, Revision
from repomind.ingest.paths import relative_path
from repomind.search.changes import Comparison, compare
from repomind.search.corpus import Corpus, Data
from repomind.search.graph import RELATIONS, related_tests, trace_paths, walk
from repomind.search.retrieval import Retriever, Search
from repomind.telemetry import observe


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    side: Literal["base", "target"] = "target"


class SearchCode(Args):
    query: str = Field(min_length=1, max_length=4000)
    prefix: str = Field(default="", max_length=1024)
    kind: str | None = Field(default=None, max_length=50)


class ResolveSymbol(Args):
    name: str = Field(min_length=1, max_length=512)
    module: str | None = Field(default=None, max_length=512)


class ReadSource(Args):
    file_id: str = Field(min_length=1, max_length=100)
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)


class SymbolArgs(Args):
    node_id: str = Field(min_length=1, max_length=100)


class Neighbors(SymbolArgs):
    direction: Literal["in", "out", "both"] = "out"
    depth: int = Field(default=1, ge=1, le=3)
    types: list[str] = Field(default_factory=lambda: list(RELATIONS), max_length=7)


class TracePath(Args):
    source: str = Field(min_length=1, max_length=100)
    target: str = Field(min_length=1, max_length=100)
    types: list[str] = Field(default_factory=lambda: ["calls"], max_length=7)


class GetDiff(Args):
    path: str | None = Field(default=None, max_length=1024)
    symbol: str | None = Field(default=None, max_length=512)


class GetHistory(Args):
    path: str = Field(min_length=1, max_length=1024)
    page: int = Field(default=1, ge=1, le=20)
    since: AwareDatetime | None = None


ACTIONS: dict[str, type[Args]] = {
    "search_code": SearchCode,
    "resolve_symbol": ResolveSymbol,
    "read_source": ReadSource,
    "neighbors": Neighbors,
    "trace_path": TracePath,
    "find_tests": SymbolArgs,
    "get_diff": GetDiff,
    "get_history": GetHistory,
    "get_coverage": Args,
}
type EventCallback = Callable[[str, str, Data], None]


class StopGathering(Exception):
    pass


def _invalid() -> Problem:
    return Problem("INVALID_TOOL", "Запрошенная операция недоступна или её параметры неверны.")


class Toolbox:
    def __init__(
        self,
        book: EvidenceBook,
        retriever: Retriever,
        mode: str,
        *,
        selected: str | None = None,
        github: GitHub | None = None,
        variant: str = "B4",
        on_event: EventCallback | None = None,
        check: Callable[[], None] | None = None,
    ):
        self.book = book
        self.retriever = retriever
        self.mode = mode
        self.selected = selected
        self.github = github
        self.variant = variant
        self.on_event = on_event
        self.check = check
        self.trail: list[Data] = []
        self.queries: list[Search] = []
        self.comparison: Comparison | None = None
        self.attempted: set[str] = set()
        self.discovered: set[str] = set()
        self.empty_steps = 0
        self.observations: list[Data] = []
        self.history: list[Data] = []
        self.maximum = book.target.db.settings.limits.tools

    @property
    def allowed(self) -> list[str]:
        names = list(ACTIONS)
        if not self.github:
            names.remove("get_history")
        if not self.book.base or self.mode != "compare":
            names.remove("get_diff")
        return (
            names
            if self.variant == "B4"
            else [name for name in names if name in {"get_diff", "search_code"}]
        )

    def _emit(self, kind: str, **data: Any) -> None:
        if self.on_event:
            self.on_event(kind, "tools", data)

    def invoke(self, action: str, **params: Any) -> Data:
        if self.check:
            self.check()
        if action not in self.allowed:
            raise _invalid()
        try:
            args = ACTIONS[action].model_validate(params)
        except ValidationError:
            raise _invalid() from None
        corpus = self.book.target if args.side == "target" else self.book.base
        if corpus is None or (args.side == "base" and self.mode != "compare"):
            raise _invalid()
        if isinstance(args, (Neighbors, TracePath)) and (
            not args.types or set(args.types) - set(RELATIONS)
        ):
            raise _invalid()
        canonical = args.model_dump(mode="json")
        key = action + json.dumps(canonical, sort_keys=True)
        if key in self.attempted:
            raise StopGathering("REPEATED_TOOL")
        if self.empty_steps >= 2:
            raise StopGathering("NO_NEW_SOURCES")
        if len(self.trail) >= self.maximum:
            raise StopGathering("TOOL_LIMIT")
        self.attempted.add(key)
        attempt: Data = {"name": action, "arguments": canonical}
        self.trail.append(attempt)
        self._emit("tool_started", name=action)
        start = time.monotonic()
        old = len(self.book.records)
        try:
            with observe("tool", action) as sample:
                data = self._execute(corpus, args)
                sample.counts.update(
                    evidence=len(self.book.records), added=len(self.book.records) - old
                )
            markers = set(self._markers(data))
            gained = len(markers - self.discovered)
            self.discovered.update(markers)
            if gained or len(self.book.records) > old:
                self.empty_steps = 0
            else:
                self.empty_steps += 1
            attempt.update(added=gained, status="ok")
            self.observations.append({"tool": action, "side": args.side, "data": data})
            return data
        except Problem as exc:
            attempt.update(status=exc.code)
            raise
        finally:
            elapsed = round(1000 * (time.monotonic() - start))
            attempt["duration_ms"] = elapsed
            self._emit(
                "tool_finished",
                name=action,
                duration_ms=elapsed,
                evidence_count=len(self.book.records),
            )

    @staticmethod
    def _markers(value: Any) -> list[str]:
        if isinstance(value, dict):
            keys = [str(value[k]) for k in ("id", "sha", "path", "evidence_id") if k in value]
            for child in value.values():
                keys.extend(Toolbox._markers(child))
            return keys
        if isinstance(value, list):
            return [item for child in value for item in Toolbox._markers(child)]
        return []

    def _execute(self, c: Corpus, args: Args) -> Data:
        if isinstance(args, SearchCode):
            if args.prefix:
                relative_path(args.prefix.removesuffix("/"))
            engine = (
                self.retriever
                if c is self.book.target
                else Retriever(c, self.retriever.encoder, self.retriever.reranker)
            )
            search = engine.run(
                args.query,
                self.mode,
                selected=self.selected if c is self.book.target else None,
                prefix=args.prefix,
                kind=args.kind,
                variant=self.variant,
            )
            self.queries.append(search)
            return {
                "items": [{**row, "file_id": c.file(row["path"]).id} for row in search.rows(c)[:20]]
            }
        if isinstance(args, ResolveSymbol):
            name = f"{args.module}.{args.name}" if args.module else args.name
            return {
                "items": [
                    {**c.definition(n), "file_id": c.file(n.path).id} for n in c.resolve(name)[:10]
                ]
            }
        if isinstance(args, ReadSource):
            path = c.node(args.file_id).path
            if c.file(path).id != args.file_id or args.end_line < args.start_line:
                raise _invalid()
            end = min(args.start_line + 119, args.end_line, c.file(path).line_count)
            eid = self.book.add(c, path, args.start_line, end)
            if not eid:
                raise StopGathering("CONTEXT_LIMIT")
            return {**self.book.records[eid], "evidence_id": eid, "truncated": args.end_line > end}
        if isinstance(args, Neighbors):
            graph = walk(c, [args.node_id], args.direction, args.depth, tuple(args.types), 21, 20)
            return {
                "nodes": [c.definition(c.node(n)) for n in graph.nodes if n != args.node_id],
                "edges": [c.relation(e) for e in graph.edges],
                "truncated": graph.truncated,
                "reason": graph.reason,
            }
        if isinstance(args, TracePath):
            paths, truncated = trace_paths(c, args.source, args.target, tuple(args.types))
            return {
                "paths": [[c.relation(e) for e in path] for path in paths],
                "truncated": truncated,
            }
        if isinstance(args, SymbolArgs):
            return {"items": related_tests(c, c.node(args.node_id))}
        if isinstance(args, GetDiff):
            assert self.book.base is not None
            if self.comparison is None:
                self.comparison = compare(self.book.base, self.book.target, self.check)
            items = self.comparison.changes
            if args.path:
                items = [x for x in items if args.path in {x["path"], x["old_path"]}]
            if args.symbol:
                items = [x for x in items if any(s["name"] == args.symbol for s in x["symbols"])]
            compact = [
                {k: v for k, v in row.items() if k not in {"lines", "symbols"}}
                for row in items[:20]
            ]
            return {**self.comparison.summary, "items": compact, "truncated": len(items) > 20}
        if isinstance(args, GetHistory):
            if args.path not in c.files or not self.github:
                raise not_found()
            revision = Revision(Project(c.repo.external_id, c.repo.name, ""), c.snapshot.sha)
            commits = self.github.history(revision, args.path, args.page, args.since)
            self.history = commits
            return {
                "items": commits,
                "page": args.page,
                "next_page": args.page + 1 if len(commits) == 20 and args.page < 20 else None,
            }
        return {
            "sha": c.snapshot.sha,
            "channels": c.snapshot.manifest["channels"],
            "coverage": {k: v for k, v in c.snapshot.manifest["coverage"].items() if k != "skips"},
        }
