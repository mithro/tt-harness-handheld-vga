# SPDX-License-Identifier: Apache-2.0
"""An AST census of the time limits in Python source: every value given to a wait (`sleep`,
`wait`, `join`, `deadline`, `timeout=`, a parameter named `timeout` or `*_s`/`*_ms`, its
default, or a number added to `time.monotonic()`) must be a named constant, and every
upper-case name so given is reported, for `tests/test_worst_case.py` to check against the
constants each worst-case figure counts."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field

WAITS = frozenset({"sleep", "wait", "join", "deadline"})


def is_time_name(name: str) -> bool:
    return name in ("timeout", "timeout_s") or name.endswith(("_s", "_ms"))


@dataclass
class Census:
    literals: list[str] = field(default_factory=list)  # "line N: <source>" of each literal
    names: set[str] = field(default_factory=set)  # the upper-case names given to a wait


def _name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def time_positions(trees: list[ast.Module]) -> dict[str, set[int]]:
    """For each function or method name in `trees`, the call positions (after `self`) of
    its time parameters."""
    found: dict[str, set[int]] = {}
    for tree in trees:
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                params = [a.arg for a in (*node.args.posonlyargs, *node.args.args)]
                if params[:1] in (["self"], ["cls"]):
                    params = params[1:]
                found.setdefault(node.name, set()).update(
                    i for i, p in enumerate(params) if is_time_name(p)
                )
    return found


def _is_str_join(call: ast.Call) -> bool:
    """`"sep".join(...)`: a string's join, not a thread's."""
    func = call.func
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "join"
        and isinstance(func.value, ast.Constant)
        and isinstance(func.value.value, str | bytes)
    )


def _terms(node: ast.expr) -> list[ast.expr]:
    """The terms of a chain of `+`."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return [*_terms(node.left), *_terms(node.right)]
    return [node]


def _is_monotonic(node: ast.expr) -> bool:
    return isinstance(node, ast.Call) and _name(node.func) == "monotonic"


def _given(expr: ast.expr, source: str, out: Census) -> None:
    """The literals and upper-case names in `expr`, not looking into calls (each call is
    looked at on its own)."""
    stack = [expr]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Call):
            continue
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, int | float)
            and not isinstance(node.value, bool)
        ):
            out.literals.append(f"line {node.lineno}: {ast.get_source_segment(source, expr)}")
        elif isinstance(node, ast.Name) and node.id.isupper():
            out.names.add(node.id)
        elif isinstance(node, ast.Attribute) and node.attr.isupper():
            out.names.add(node.attr)
            continue
        stack.extend(ast.iter_child_nodes(node))


def census(
    source: str,
    positions: dict[str, set[int]],
    functions: frozenset[str] | None = None,
) -> Census:
    """The census of `source` (only inside `functions`, when given)."""
    tree = ast.parse(source)
    out = Census()
    roots: list[ast.AST] = [tree]
    if functions is not None:
        roots = [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name in functions
        ]
        assert {n.name for n in roots} == set(functions), "a load-path function is missing"
    for root in roots:
        for node in ast.walk(root):
            if isinstance(node, ast.Call):
                name = _name(node.func)
                if _is_str_join(node):
                    continue
                for i, arg in enumerate(node.args):
                    if name in WAITS or i in positions.get(name or "", ()):
                        _given(arg, source, out)
                for kw in node.keywords:
                    if name in WAITS or (kw.arg is not None and is_time_name(kw.arg)):
                        _given(kw.value, source, out)
            elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                terms = _terms(node)  # `monotonic() + a + 2` is `(monotonic() + a) + 2`
                if any(_is_monotonic(t) for t in terms):
                    for t in terms:
                        if not _is_monotonic(t):
                            _given(t, source, out)
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                args = node.args
                positional = [*args.posonlyargs, *args.args]
                for a, d in zip(positional[len(positional) - len(args.defaults) :], args.defaults):
                    if is_time_name(a.arg):
                        _given(d, source, out)
                for a, d in zip(args.kwonlyargs, args.kw_defaults):
                    if d is not None and is_time_name(a.arg):
                        _given(d, source, out)
    return out
