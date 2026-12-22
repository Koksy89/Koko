"""`treewalk` against `ast`, over this project's own source and every node type."""

from __future__ import annotations

import ast
from pathlib import Path

from cascade_map.treewalk import TreeVisitor, child_nodes, walk_tree

SOURCES = sorted((Path(__file__).resolve().parents[1] / "src").rglob("*.py"))
MARKERS = (ast.expr_context, ast.operator, ast.unaryop, ast.boolop, ast.cmpop)
EVERY_KIND = """
async def f(a, /, b: int = 1, *c, d=2, **e) -> str:
    async with x as y, z: pass
    async for i in j: await k
    return [m async for m in n if o]
match p:
    case {"a": 1, **rest} | [1, *q] | K(x=2) | None if r: pass
try: pass
except* (A, B) as err: raise C from err
global_ = lambda *s, t=1: (yield)
del u[1:2, ...]; v += -w; print(f"{x!r:>{y}}", *a, **b)
if (g := 1) < 2 <= 3 and not h or {1, 2} or {**i, 3: 4}: import os.path as q
"""


def _same(tree: ast.AST) -> int:
    expected = [n for n in ast.walk(tree) if not isinstance(n, MARKERS)]
    got = walk_tree(tree)
    assert len(got) == len(expected) and all(a is b for a, b in zip(got, expected))
    for node in expected:
        plain = [n for n in ast.iter_child_nodes(node) if not isinstance(n, MARKERS)]
        mine = child_nodes(node)
        assert len(plain) == len(mine) and all(a is b for a, b in zip(mine, plain))
    return len(expected)


def test_same_nodes_in_the_same_order_as_ast() -> None:
    assert sum(_same(ast.parse(path.read_text(encoding="utf-8"))) for path in SOURCES) > 100_000
    assert _same(ast.parse(EVERY_KIND)) > 100


def test_visitor_calls_the_same_handlers_in_the_same_order() -> None:
    def build(base: type) -> list[object]:
        class Seen(base):  # type: ignore[misc, valid-type]
            def __init__(self) -> None:
                self.nodes: list[object] = []

            def visit_Name(self, node: ast.Name) -> None:
                self.nodes.append(node)

            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                self.nodes.append(node)
                self.generic_visit(node)

        seen = Seen()
        seen.visit(tree)
        return seen.nodes

    tree = ast.parse(SOURCES[-1].read_text(encoding="utf-8"))
    plain, mine = build(ast.NodeVisitor), build(TreeVisitor)
    assert len(plain) > 50 and [id(n) for n in plain] == [id(n) for n in mine]
