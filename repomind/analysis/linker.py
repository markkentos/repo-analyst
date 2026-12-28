"""Conservative name resolution across modules. No suffix guesses for dynamic calls."""

from __future__ import annotations

import builtins
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any

from repomind.analysis.parser import Binding, Parsed, Symbol, Use, stable_id


@dataclass(slots=True)
class Edge:
    id: str
    source: str
    target: str
    type: str
    path: str
    start_line: int
    end_line: int
    method: str
    resolution: str
    expression: str
    guards: list[dict[str, Any]]


@dataclass(slots=True)
class Unknown:
    source: str
    type: str
    path: str
    start_line: int
    end_line: int
    expression: str
    reason: str
    guards: list[dict[str, Any]]


@dataclass(slots=True)
class Graph:
    nodes: dict[str, Symbol]
    edges: list[Edge]
    unresolved: list[Unknown]


@dataclass(frozen=True, slots=True)
class Match:
    target: Symbol | None
    method: str
    candidate: bool = False


class Resolver:
    def __init__(self, units: Iterable[Parsed], test_paths: set[str]):
        self.test_paths = test_paths
        self.nodes: dict[str, Symbol] = {}
        self.names: dict[str, list[Symbol]] = defaultdict(list)
        self.bindings: dict[tuple[str, str], list[Binding]] = defaultdict(list)
        self.members: dict[tuple[str, str], list[Symbol]] = defaultdict(list)
        self.bases: dict[str, list[str]] = defaultdict(list)
        self.subclasses: dict[str, set[str]] = defaultdict(set)
        self.uses: list[Use] = []
        self.edges: dict[str, Edge] = {}
        self.unresolved: list[Unknown] = []
        for unit in units:
            for definition in unit.symbols:
                # Keep the reusable AST independent of the files present in this revision.
                symbol = replace(definition, meta=definition.meta.copy())
                if "imports" in symbol.meta:
                    symbol.meta["imports"] = [dict(b) for b in symbol.meta["imports"]]
                self.nodes[symbol.id] = symbol
                if symbol.kind != "file":
                    self.names[symbol.qualname].append(symbol)
                if symbol.parent_id:
                    self.members[symbol.parent_id, symbol.name].append(symbol)
            for entry in unit.bindings:
                self.bindings[entry.scope, entry.name].append(entry)
            self.uses.extend(unit.uses)
        for symbol in self.nodes.values():
            if symbol.kind in {"method", "function"} and symbol.parent_id:
                for decorator in symbol.decorators:
                    root, _, attr = decorator.partition(".")
                    binding = self._lookup(symbol.parent_id, root, symbol.start_line)
                    if not isinstance(binding, Binding) or binding.kind != "import":
                        continue
                    target = ".".join(filter(None, (binding.value, attr)))
                    if target in {
                        "typing.overload",
                        "typing_extensions.overload",
                    } and not self.names.get(target.split(".")[0]):
                        symbol.meta["overload"] = True
                        break

    @staticmethod
    def _unique(options: list[Symbol], method: str) -> Match:
        implementations = [
            node
            for node in options
            if not node.path.endswith(".pyi") and not node.meta.get("overload")
        ]
        candidates = implementations or options
        if len(candidates) != 1:
            return Match(None, "ambiguous" if candidates else "external_or_missing")
        return Match(candidates[0], method, not implementations)

    def _qualified(self, path: str, seen: frozenset[str] = frozenset()) -> Match:
        if path in seen or len(seen) > 16:
            return Match(None, "import_cycle")
        if direct := self.names.get(path):
            return self._unique(direct, "import")
        # A package may re-export a definition from a child module.
        segments = path.split(".")
        for i in range(len(segments) - 1, 0, -1):
            module = ".".join(segments[:i])
            scope = self._unique(self.names.get(module, []), "import").target
            if not scope or scope.kind != "module":
                continue
            imports = [
                b for b in self.bindings.get((scope.id, segments[i]), []) if b.kind == "import"
            ]
            if len(imports) == 1:
                name = ".".join([imports[0].value, *segments[i + 1 :]])
                return self._qualified(name, seen | {path})
        return Match(None, "external_or_missing")

    def _member(
        self,
        owner: Symbol,
        name: str,
        *,
        inherited_only: bool = False,
    ) -> Match:
        if not inherited_only and (direct := self.members.get((owner.id, name))):
            return self._unique(direct, "member")
        # A diamond-shaped hierarchy may have exponentially many paths. Visit an
        # ancestor once, stopping at its first declaration on that branch.
        candidates: dict[str, Symbol] = {}
        seen = {owner.id}
        pending = list(self.bases.get(owner.id, ()))
        while pending:
            base = pending.pop()
            if base == owner.id:
                return Match(None, "inheritance_cycle")
            if base in seen:
                continue
            seen.add(base)
            if declared := self.members.get((base, name)):
                match = self._unique(declared, "member")
                if not match.target:
                    return match
                candidates[match.target.id] = match.target
            else:
                pending.extend(self.bases.get(base, ()))
        return self._unique(list(candidates.values()), "inherited_member")

    def _overridden(self, owner_id: str, name: str) -> bool:
        seen: set[str] = set()
        queue = list(self.subclasses.get(owner_id, ()))
        while queue:
            subclass = queue.pop()
            if subclass in seen:
                continue
            if (subclass, name) in self.members:
                return True
            seen.add(subclass)
            queue.extend(self.subclasses.get(subclass, ()))
        return False

    def _lookup(self, scope_id: str, name: str, line: int) -> Binding | str:
        scope: Symbol | None = self.nodes[scope_id]
        module_only = False
        while scope and scope.kind != "file":
            choices = self.bindings.get((scope.id, name), [])
            if scope.kind == "class" and scope.id != scope_id:
                choices = []  # method bodies have no implicit class namespace
            if any(b.kind == "global" for b in choices):
                module_only = True
            if any(b.kind == "nonlocal" for b in choices):
                choices = []
            if choices and (not module_only or scope.kind == "module"):
                applicable = [b for b in choices if scope.id != scope_id or b.line <= line]
                if not applicable:
                    return "local_shadow"
                distinct = {(b.kind, b.value) for b in applicable}
                if len(distinct) > 1:
                    if all(b.kind == "definition" for b in applicable):
                        concrete = [
                            b for b in applicable if not self.nodes[b.value].meta.get("overload")
                        ]
                        if len(concrete) == 1 and concrete[0] == applicable[-1]:
                            return concrete[0]
                    if applicable[-1].kind in {"parameter", "local"}:
                        return "local_shadow"
                    return "ambiguous"
                return applicable[-1]
            scope = self.nodes.get(scope.parent_id or "")
        return "builtin" if name in vars(builtins) else "undeclared"

    def _resolve(
        self, scope: str, name: str, line: int, seen: frozenset[str] = frozenset()
    ) -> Match:
        if not name or name in seen or len(seen) > 8:
            return Match(None, "expression_or_alias_cycle")
        root, *attrs = name.split(".")
        if root == "super()":
            method = self.nodes[scope]
            owner = self.nodes.get(method.parent_id or "")
            if not owner or owner.kind != "class" or len(attrs) != 1:
                return Match(None, "dynamic_super")
            return self._member(owner, attrs[0], inherited_only=True)
        binding = self._lookup(scope, root, line)
        if isinstance(binding, str):
            return Match(None, binding)
        if binding.kind == "import":
            direct = self._qualified(".".join([binding.value, *attrs]))
            if direct.target or not attrs:
                return direct
            result = self._qualified(binding.value)
        elif binding.kind in {"definition", "receiver"}:
            result = Match(self.nodes[binding.value], binding.kind)
        elif binding.kind == "parameter" and attrs:
            # An annotation is a hypothesis, never proof of a receiver's runtime class.
            function = self.nodes[binding.scope]
            annotation = next(
                (
                    p["type"]
                    for p in function.meta.get("parameters", ())
                    if p["name"] == binding.name
                ),
                "",
            ).strip("'\"")
            if not function.parent_id or not all(n.isidentifier() for n in annotation.split(".")):
                return Match(None, "parameter")
            annotated = self._resolve(function.parent_id, annotation, binding.line, seen | {name})
            if not annotated.target or annotated.target.kind != "class":
                return Match(None, "parameter")
            result = Match(annotated.target, "annotation", True)
        elif binding.kind in {"alias", "instance", "context", "async_context"}:
            target = self._resolve(binding.scope, binding.value, binding.line, seen | {name})
            if not target.target:
                return target
            if binding.kind != "alias" and (target.target.kind != "class" or not attrs):
                return Match(None, "factory_or_expression")
            if binding.kind in {"context", "async_context"}:
                enter_name = "__aenter__" if binding.kind == "async_context" else "__enter__"
                enter = self._member(target.target, enter_name).target
                if enter is None or not enter.meta.get("returns_receiver"):
                    return Match(None, "unknown_context_value")
            result = Match(target.target, binding.kind, binding.kind != "alias" or target.candidate)
        else:
            return Match(None, "parameter" if binding.kind == "parameter" else "local_shadow")
        for attr in attrs:
            owner = result.target
            if owner is None or owner.kind not in {"class", "module"}:
                return Match(None, "unknown_receiver")
            member = self._member(owner, attr)
            if not member.target:
                return member
            virtual = binding.kind == "receiver" and self._overridden(owner.id, attr)
            method_name = "overridable" if virtual else f"{result.method}.{member.method}"
            result = Match(
                member.target, method_name, result.candidate or member.candidate or virtual
            )
        return result

    def _edge(self, use: Use, match: Match, kind: str) -> None:
        assert match.target is not None
        source = self.nodes[use.source]
        key = stable_id(
            use.source, match.target.id, kind, use.start_line, use.end_line, use.expression
        )
        self.edges[key] = Edge(
            key,
            use.source,
            match.target.id,
            kind,
            source.path,
            use.start_line,
            use.end_line,
            match.method,
            "candidate" if match.candidate else "resolved",
            use.expression,
            use.guards,
        )

    def _link(self, use: Use) -> None:
        source = self.nodes[use.source]
        if use.reason:
            match = Match(None, use.reason)
        elif use.kind == "imports":
            match = self._qualified(use.name)
        else:
            match = self._resolve(use.scope, use.name, use.start_line)
        target = match.target
        if target and target.meta.get("overload") and use.kind == "calls":
            match = Match(None, "overload_without_implementation")
            target = None
        if target and use.kind == "inherits" and target.kind != "class":
            match = Match(None, "unknown_base")
            target = None
        if target and use.kind == "calls" and target.kind not in {"function", "method", "class"}:
            match = Match(None, "dynamic_callable")
            target = None
        if target:
            if use.kind == "imports" and source.kind == "module":
                for binding in source.meta.get("imports", ()):
                    if binding["source"] == use.name and binding["line"] == use.start_line:
                        binding["target"] = target.id
            self._edge(use, match, use.kind)
            if use.kind == "inherits":
                self.bases[use.source].append(target.id)
                self.subclasses[target.id].add(use.source)
            if source.path in self.test_paths and target.path not in self.test_paths:
                self._edge(use, match, "tests")
        elif use.kind != "references" or (
            "." in use.name and match.method not in {"builtin", "undeclared", "local_shadow"}
        ):
            self.unresolved.append(
                Unknown(
                    source.id,
                    use.kind,
                    source.path,
                    use.start_line,
                    use.end_line,
                    use.expression,
                    match.method,
                    use.guards,
                )
            )

    def link(self) -> Graph:
        for node in self.nodes.values():
            if node.parent_id:
                use = Use(
                    node.parent_id,
                    node.parent_id,
                    "contains",
                    node.name,
                    node.name,
                    node.start_line,
                    node.meta.get("def_line", node.start_line),
                    [],
                )
                self._edge(use, Match(node, "syntax"), "contains")
        # Finish the inheritance index before resolving calls, including forward references.
        for inherited in (True, False):
            for use in self.uses:
                if (use.kind == "inherits") == inherited:
                    self._link(use)
        return Graph(self.nodes, list(self.edges.values()), self.unresolved)
