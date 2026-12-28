"""First pass. This file must be runnable by an isolated Python with no site packages."""

from __future__ import annotations

import ast
import hashlib
import json
import sys
from dataclasses import asdict, dataclass, field
from typing import Any

type Definition = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


def stable_id(*parts: object) -> str:
    payload = json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()[:32]


@dataclass(slots=True)
class Symbol:
    id: str
    path: str
    name: str
    qualname: str
    kind: str
    parent_id: str | None
    start_line: int
    end_line: int
    signature: str = ""
    doc: str = ""
    decorators: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class Binding:
    scope: str
    name: str
    line: int
    kind: str
    value: str = ""


@dataclass(slots=True)
class Use:
    source: str
    scope: str
    kind: str
    name: str
    expression: str
    start_line: int
    end_line: int
    guards: list[dict[str, Any]]
    reason: str = ""


@dataclass(slots=True)
class Parsed:
    symbols: list[Symbol] = field(default_factory=list)
    bindings: list[Binding] = field(default_factory=list)
    uses: list[Use] = field(default_factory=list)

    @classmethod
    def load(cls, data: dict[str, Any]) -> Parsed:
        return cls(
            [Symbol(**row) for row in data["symbols"]],
            [Binding(**row) for row in data["bindings"]],
            [Use(**row) for row in data["uses"]],
        )


def module_name(path: str) -> str:
    parts = path.rsplit(".", 1)[0].split("/")
    if len(parts) > 1 and parts[0] == "src":
        parts.pop(0)
    if len(parts) > 1 and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def render(node: ast.AST | None, size: int = 280) -> str:
    if node is None:
        return ""
    return ast.unparse(node)[:size]


def dotted(expr: ast.AST | None) -> str:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        base = dotted(expr.value)
        return f"{base}.{expr.attr}" if base else ""
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "super"
        and not expr.args
    ):
        return "super()"
    return ""


def signature(node: Definition) -> str:
    if isinstance(node, ast.ClassDef):
        params = ", ".join(render(base) for base in [*node.bases, *node.keywords])
        return f"class {node.name}" + (f"({params})" if params else "")
    prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
    result = " -> " + render(node.returns) if node.returns else ""
    return f"{prefix}def {node.name}({render(node.args, 2048)}){result}"


def parameters(args: ast.arguments) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    positional = [*args.posonlyargs, *args.args]
    padding = len(positional) - len(args.defaults)
    for i, arg in enumerate(positional):
        default = args.defaults[i - padding] if i >= padding else None
        result.append(
            {
                "name": arg.arg,
                "kind": "positional_only" if i < len(args.posonlyargs) else "positional",
                "required": default is None,
                "default": render(default),
                "type": render(arg.annotation),
            }
        )
    for arg, default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        result.append(
            {
                "name": arg.arg,
                "kind": "keyword_only",
                "required": default is None,
                "default": render(default),
                "type": render(arg.annotation),
            }
        )
    for variadic, kind in ((args.vararg, "args"), (args.kwarg, "kwargs")):
        if variadic:
            result.append(
                {
                    "name": variadic.arg,
                    "kind": kind,
                    "required": False,
                    "default": "",
                    "type": render(variadic.annotation),
                }
            )
    return result


def last(node: ast.AST) -> int:
    return int(getattr(node, "end_lineno", None) or getattr(node, "lineno", 1) or 1)


class Visitor(ast.NodeVisitor):
    def __init__(self, path: str, line_count: int):
        self.path = path
        self.module = module_name(path)
        self.parsed = Parsed()
        self.guards: list[dict[str, Any]] = []
        self.owner = self._symbol(path, "file", 1, line_count, None, 0)
        self.owner = self._symbol(
            self.module.rsplit(".", 1)[-1], "module", 1, line_count, self.owner, 0
        )
        self.owner.meta["executable"] = path.endswith("__main__.py")
        self.hidden: list[set[str]] = []

    def _symbol(
        self, name: str, kind: str, start: int, end: int, parent: Symbol | None, col: int
    ) -> Symbol:
        qualified = name
        if kind == "module":
            qualified = self.module
        elif parent:
            qualified = f"{parent.qualname}.{name}"
        item = Symbol(
            stable_id(self.path, qualified, kind, start, col),
            self.path,
            name,
            qualified,
            kind,
            parent.id if parent else None,
            start,
            end,
        )
        self.parsed.symbols.append(item)
        return item

    def _bind(self, name: str, line: int, kind: str, value: str = "") -> None:
        self.parsed.bindings.append(Binding(self.owner.id, name, line, kind, value))

    def _use(
        self,
        node: ast.expr | ast.stmt,
        kind: str,
        *,
        name: str | None = None,
        source: Symbol | None = None,
        expression: str | None = None,
        reason: str = "",
    ) -> None:
        name = dotted(node) if name is None else name
        if any(name.split(".")[0] in scope for scope in self.hidden):
            reason = "local_shadow"
        self.parsed.uses.append(
            Use(
                (source or self.owner).id,
                self.owner.id,
                kind,
                name,
                expression if expression is not None else render(node),
                node.lineno,
                last(node),
                self._guards(),
                reason,
            )
        )

    def _guards(self) -> list[dict[str, Any]]:
        nearest = self.guards[-4:]
        if len(self.guards) > 4:
            nearest[0] = {**nearest[0], "outer_omitted": True}
        return nearest

    def _action(
        self, node: ast.stmt | ast.expr, kind: str, *, header: str = "", end: int | None = None
    ) -> None:
        """Record short executable statements separately from comments and docstrings."""
        if self.owner.kind not in {"method", "function"} or self.hidden:
            return
        finish = end if end is not None else last(node)
        if finish - node.lineno > 5:
            return
        items = self.owner.meta.setdefault("actions", [])
        if len(items) >= 128:
            self.owner.meta["actions_truncated"] = True
            return
        text = header or render(node, 225)
        if len(text) > 224 or "\n" in text:
            return
        items.append(
            {
                "kind": kind,
                "line": node.lineno,
                "end": finish,
                "text": text,
                "guards": self._guards(),
            }
        )

    def _control(self, node: ast.AST, kind: str, expr: ast.AST | None) -> dict[str, Any]:
        mark = {
            "kind": kind,
            "line": getattr(node, "lineno", 1),
            "end": last(expr or node),
            "text": render(expr),
        }
        self.owner.meta.setdefault("control", []).append(mark)
        return mark

    def visit_Module(self, node: ast.Module) -> None:
        self.owner.doc = (ast.get_docstring(node) or "")[:2048]
        self.owner.meta["blocks"] = [stmt.lineno for stmt in node.body]
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._definition(node, "class")

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._definition(node, "method" if self.owner.kind == "class" else "function")

    visit_AsyncFunctionDef = visit_FunctionDef

    def _definition(self, node: Definition, kind: str) -> None:
        start = min([node.lineno, *(deco.lineno for deco in node.decorator_list)])
        symbol = self._symbol(node.name, kind, start, last(node), self.owner, node.col_offset)
        symbol.signature = signature(node)
        symbol.doc = (ast.get_docstring(node) or "")[:2048]
        symbol.decorators = [render(deco) for deco in node.decorator_list]
        symbol.meta = {
            "def_line": node.lineno,
            "async": isinstance(node, ast.AsyncFunctionDef),
            "header_end": max(node.lineno, node.body[0].lineno - 1),
            "blocks": [stmt.lineno for stmt in node.body],
        }
        for deco in node.decorator_list:
            target = deco.func if isinstance(deco, ast.Call) else deco
            self._use(deco, "decorated_by", name=dotted(target), source=symbol)
            if isinstance(deco, ast.Call):
                for arg in [*deco.args, *deco.keywords]:
                    self.visit(arg)
        if isinstance(node, ast.ClassDef):
            symbol.meta["bases"] = [render(base) for base in node.bases]
            for base in node.bases:
                target = base.value if isinstance(base, ast.Subscript) else base
                self._use(base, "inherits", name=dotted(target), source=symbol)
        else:
            symbol.meta["parameters"] = parameters(node.args)
            if (
                kind == "method"
                and node.name in {"__enter__", "__aenter__"}
                and symbol.meta["parameters"]
            ):
                # Only a final, unconditional return of the receiver. An arbitrary context
                # manager can yield an unrelated object, even when it is a local class.
                final = node.body[-1]
                if (
                    not node.decorator_list
                    and isinstance(final, ast.Return)
                    and isinstance(final.value, ast.Name)
                    and final.value.id == symbol.meta["parameters"][0]["name"]
                    and not any(
                        isinstance(n, (ast.Return, ast.Yield, ast.YieldFrom))
                        or (
                            isinstance(n, ast.Name)
                            and n.id == final.value.id
                            and isinstance(n.ctx, ast.Store)
                        )
                        for statement in node.body[:-1]
                        for n in ast.walk(statement)
                    )
                ):
                    symbol.meta["returns_receiver"] = True
            for default in [*node.args.defaults, *node.args.kw_defaults]:
                if default:
                    self.visit(default)
        self._bind(node.name, node.lineno, "definition", symbol.id)
        previous, self.owner = self.owner, symbol
        previous_guards, self.guards = self.guards, []
        if not isinstance(node, ast.ClassDef):
            for index, param in enumerate(symbol.meta["parameters"]):
                receiver = (
                    kind == "method"
                    and index == 0
                    and not {"staticmethod", "builtins.staticmethod"}.intersection(
                        symbol.decorators
                    )
                )
                self._bind(
                    param["name"],
                    node.lineno,
                    "receiver" if receiver else "parameter",
                    previous.id if receiver else "",
                )
        for stmt in node.body:
            self.visit(stmt)
        self.owner, self.guards = previous, previous_guards

    def visit_Import(self, node: ast.Import) -> None:
        for item in node.names:
            root = item.name.split(".")[0]
            self._bind(
                item.asname or root, node.lineno, "import", item.name if item.asname else root
            )
            self._use(node, "imports", name=item.name)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        prefix = node.module or ""
        if node.level:
            package = self.module.split(".")
            if not self.path.endswith(("__init__.py", "__init__.pyi")):
                package = package[:-1]
            up = node.level - 1
            base = package[: len(package) - up] if up < len(package) else ["<outside>"]
            prefix = ".".join([*base, *([prefix] if prefix else [])])
        for item in node.names:
            target = prefix + "." + item.name
            self._bind(item.asname or item.name, node.lineno, "import", target)
            if self.owner.kind == "module" and item.name != "*":
                self.owner.meta.setdefault("imports", []).append(
                    {"name": item.asname or item.name, "source": target, "line": node.lineno}
                )
            self._use(node, "imports", name=target, reason="wildcard" if item.name == "*" else "")

    def visit_With(self, node: ast.With | ast.AsyncWith) -> None:
        # Preserve acquisition order, including multiple context managers in one statement.
        # A header does not include the body or imply that a manager was entered at runtime.
        if len(node.items) <= 8:
            prefix = "async with " if isinstance(node, ast.AsyncWith) else "with "
            final = node.items[-1]
            self._action(
                node,
                "with",
                header=prefix + ", ".join(render(item, 225) for item in node.items),
                end=last(final.optional_vars or final.context_expr),
            )
        for item in node.items:
            ctx = item.context_expr
            self.visit(ctx)
            target = item.optional_vars
            if not target:
                continue
            if isinstance(target, ast.Name) and isinstance(ctx, ast.Call) and dotted(ctx.func):
                self._bind(
                    target.id,
                    target.lineno,
                    "async_context" if isinstance(node, ast.AsyncWith) else "context",
                    dotted(ctx.func),
                )
            else:
                self.visit(target)
        for statement in node.body:
            self.visit(statement)

    visit_AsyncWith = visit_With

    def visit_Global(self, node: ast.Global) -> None:
        for name in node.names:
            self._bind(name, node.lineno, "global")

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        for name in node.names:
            self._bind(name, node.lineno, "nonlocal")

    def _assign(self, target: ast.expr, node: ast.AST, value: ast.expr | None) -> None:
        if isinstance(target, (ast.List, ast.Tuple)):
            for child in target.elts:
                self._assign(child, node, None)
        elif isinstance(target, ast.Name):
            kind, key = "local", ""
            if self.owner.kind in {"module", "class"}:
                symbol = self._symbol(
                    target.id, "variable", target.lineno, last(node), self.owner, target.col_offset
                )
                symbol.signature = render(node, 256)
                kind, key = "definition", symbol.id
            if isinstance(value, ast.Call) and dotted(value.func):
                kind, key = "instance", dotted(value.func)
            elif dotted(value):
                kind, key = "alias", dotted(value)
            self._bind(target.id, target.lineno, kind, key)

    def visit_Assign(self, node: ast.Assign) -> None:
        self._action(node, "assign")
        self.visit(node.value)
        for target in node.targets:
            self._assign(target, node, node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value:
            self._action(node, "assign")
            self.visit(node.value)
        self._assign(node.target, node, node.value)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self._action(node, "assign")
        self.generic_visit(node)

    def visit_Expr(self, node: ast.Expr) -> None:
        if isinstance(node.value, (ast.Call, ast.Await)):
            self._action(node, "call")
        elif isinstance(node.value, (ast.Yield, ast.YieldFrom)):
            self._action(node, "yield")
        self.generic_visit(node)

    def visit_Assert(self, node: ast.Assert) -> None:
        self._action(node, "assert")
        self.generic_visit(node)

    def visit_Delete(self, node: ast.Delete) -> None:
        self._action(node, "delete")
        self.generic_visit(node)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self.visit(node.value)
        self._assign(node.target, node, node.value)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self._use(node, "references", expression=node.id)
        elif isinstance(node.ctx, ast.Store):
            self._bind(node.id, node.lineno, "local")

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.ctx, ast.Load) and dotted(node):
            self._use(node, "references")
        else:
            self.visit(node.value)

    def visit_Call(self, node: ast.Call) -> None:
        name = dotted(node.func)
        reason = ""
        if name in {"getattr", "setattr", "eval", "exec", "__import__", "importlib.import_module"}:
            reason = "dynamic_lookup"
        elif not name:
            reason = (
                "dynamic_dispatch"
                if any(isinstance(n, ast.Subscript) for n in ast.walk(node.func))
                else "factory_or_expression"
            )
        self._use(node, "calls", name=name, expression=render(node.func), reason=reason)
        if not name:
            self.visit(node.func)
        for child in [*node.args, *node.keywords]:
            self.visit(child)

    def visit_If(self, node: ast.If) -> None:
        test = self._control(node, "if", node.test)
        if self.owner.kind == "module" and test["text"] in {
            "__name__ == '__main__'",
            "'__main__' == __name__",
        }:
            self.owner.meta.update(executable=True, entry_line=node.lineno)
        self.visit(node.test)
        for statements, branch in ((node.body, "if"), (node.orelse, "else")):
            self.guards.append({**test, "kind": branch})
            for statement in statements:
                self.visit(statement)
            self.guards.pop()

    def visit_IfExp(self, node: ast.IfExp) -> None:
        test = self._control(node, "if", node.test)
        self.visit(node.test)
        for expr, branch in ((node.body, "if"), (node.orelse, "else")):
            self.guards.append({**test, "kind": branch})
            self.visit(expr)
            self.guards.pop()

    def visit_BoolOp(self, node: ast.BoolOp) -> None:
        # A later operand can run only if the previous ones did not short-circuit.
        index = len(self.guards)
        branch = "if" if isinstance(node.op, ast.And) else "else"
        for i, operand in enumerate(node.values):
            self.visit(operand)
            if i + 1 < len(node.values):
                mark = self._control(operand, "operand", operand)
                self.guards.append({**mark, "kind": branch})
        del self.guards[index:]

    def visit_Match(self, node: ast.Match) -> None:
        self.visit(node.subject)
        for case in node.cases:
            self.visit(case.pattern)
            for entry in ast.walk(case.pattern):
                if isinstance(entry, (ast.MatchAs, ast.MatchStar)) and entry.name:
                    self._bind(entry.name, entry.lineno, "local")
                if isinstance(entry, ast.MatchMapping) and entry.rest:
                    self._bind(entry.rest, entry.lineno, "local")
            mark = self._control(case.pattern, "case", case.pattern)
            self.guards.append(mark)
            if case.guard:
                self.visit(case.guard)
                self.guards.append(self._control(case.guard, "if", case.guard))
            for statement in case.body:
                self.visit(statement)
            if case.guard:
                self.guards.pop()
            self.guards.pop()

    def visit_For(self, node: ast.For | ast.AsyncFor) -> None:
        self.visit(node.iter)
        self._assign(node.target, node, None)
        self.guards.append(self._control(node, "for", node.iter))
        for statement in node.body:
            self.visit(statement)
        self.guards.pop()
        for statement in node.orelse:
            self.visit(statement)

    visit_AsyncFor = visit_For

    def visit_While(self, node: ast.While) -> None:
        self.visit(node.test)
        self.guards.append(self._control(node, "while", node.test))
        for statement in node.body:
            self.visit(statement)
        self.guards.pop()
        for statement in node.orelse:
            self.visit(statement)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        self.guards.append(self._control(node, "except", node.type))
        if node.name:
            self._bind(node.name, node.lineno, "local")
        self.generic_visit(node)
        self.guards.pop()

    def visit_Return(self, node: ast.Return) -> None:
        self._action(node, "return")
        self._control(node, "return", node.value)
        self.generic_visit(node)

    def visit_Raise(self, node: ast.Raise) -> None:
        self._action(node, "raise")
        self._control(node, "raise", node.exc)
        self.generic_visit(node)

    def visit_Continue(self, node: ast.Continue) -> None:
        self._action(node, "continue")

    def visit_Break(self, node: ast.Break) -> None:
        self._action(node, "break")

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self.hidden.append({item["name"] for item in parameters(node.args)})
        self.visit(node.body)
        self.hidden.pop()

    def _comprehension(
        self, node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp
    ) -> None:
        self.hidden.append(set())
        for generator in node.generators:
            self.visit(generator.iter)
            self.hidden[-1].update(
                item.id for item in ast.walk(generator.target) if isinstance(item, ast.Name)
            )
            for cond in generator.ifs:
                self.visit(cond)
        if isinstance(node, ast.DictComp):
            self.visit(node.key)
            self.visit(node.value)
        else:
            self.visit(node.elt)
        self.hidden.pop()

    visit_ListComp = _comprehension
    visit_SetComp = _comprehension
    visit_DictComp = _comprehension
    visit_GeneratorExp = _comprehension


def parse(path: str, text: str, line_count: int) -> Parsed:
    tree = ast.parse(text, filename="<source>", mode="exec")
    visitor = Visitor(path, line_count)
    visitor.visit(tree)
    return visitor.parsed


def restrict_memory(memory_mb: int) -> None:
    cap = memory_mb * 1024 * 1024
    if sys.platform == "win32":
        import ctypes

        # JOB_OBJECT_LIMIT_PROCESS_MEMORY, JOBOBJECT_EXTENDED_LIMIT_INFORMATION (x64).
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.restype = ctypes.c_void_p
        job = ctypes.c_void_p(kernel.CreateJobObjectW(None, None))
        info = ctypes.create_string_buffer(144)
        ctypes.c_uint32.from_buffer(info, 16).value = 0x100
        ctypes.c_size_t.from_buffer(info, 112).value = cap
        if not (
            job
            and kernel.SetInformationJobObject(job, 9, info, len(info))
            and kernel.AssignProcessToJobObject(job, ctypes.c_void_p(-1))
        ):
            raise OSError("Parser memory limit unavailable")
    else:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (cap, cap))


def _main() -> None:
    restrict_memory(int(sys.argv[1]))

    def block_network(event: str, _: tuple[Any, ...]) -> None:
        if event.startswith(("socket.", "subprocess.", "os.system")):
            raise PermissionError

    sys.addaudithook(block_network)
    data = json.loads(sys.stdin.buffer.read())
    try:
        result = parse(data["path"], data["text"], data["line_count"])
        encoded = json.dumps(asdict(result), ensure_ascii=True, separators=(",", ":")).encode()
        sys.stdout.buffer.write(encoded if len(encoded) <= 16 * 1024 * 1024 else b"limit")
    except (SyntaxError, ValueError, UnicodeError):
        sys.stdout.buffer.write(b"syntax")
    except (OverflowError, MemoryError, RecursionError):
        sys.stdout.buffer.write(b"limit")


if __name__ == "__main__":
    _main()
