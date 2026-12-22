"""Walk a parsed tree in the same order as ``ast``, several times faster.

``ast.iter_child_nodes`` and ``ast.walk`` were the largest single cost of the
static stages. They run two generators per node and visit the bare markers
(``Load``, ``Store``, ``Add``, ``Eq`` ...) that are 40% of a tree and that no
stage looks at. These return lists and leave the markers out. Every other node
is returned, in the order ``ast`` gives it; `tests/test_treewalk.py` holds the
two together.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from typing import Any

#: Fields that hold a marker, or never hold a node at all.
_NOT_CHILDREN = frozenset(
    {"ctx", "op", "ops", "id", "attr", "type_comment", "kind", "module", "level",
     "conversion", "simple", "asname"}
)
_CHILD_FIELDS: dict[type, tuple[str, ...]] = {}


def _child_fields(kind: type[ast.AST]) -> tuple[str, ...]:
    fields = tuple(name for name in kind._fields if name not in _NOT_CHILDREN)
    if kind is ast.Constant:
        fields = ()
    _CHILD_FIELDS[kind] = fields
    return fields


def child_nodes(node: ast.AST) -> list[Any]:
    """`ast.iter_child_nodes(node)` as a list, without the markers."""
    kind = type(node)
    fields = _CHILD_FIELDS.get(kind)
    if fields is None:
        fields = _child_fields(kind)
    found: list[Any] = []
    for name in fields:
        value = getattr(node, name, None)
        if type(value) is list:
            for item in value:
                if isinstance(item, ast.AST):
                    found.append(item)
        elif isinstance(value, ast.AST):
            found.append(value)
    return found


def walk_tree(node: ast.AST) -> list[Any]:
    """`ast.walk(node)` as a list, without the markers."""
    found: list[Any] = [node]
    for item in found:  # grows as it is read, which is what makes it a walk
        if type(item) not in (ast.Name, ast.Constant):
            found += child_nodes(item)
    return found


class TreeVisitor(ast.NodeVisitor):
    """`ast.NodeVisitor`, looking each ``visit_X`` up once per class."""

    _handlers: dict[type, Callable[..., Any] | None] = {}

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        cls._handlers = {}

    def visit(self, node: ast.AST) -> Any:
        kind = type(node)
        try:
            handler = self._handlers[kind]
        except KeyError:
            handler = getattr(type(self), f"visit_{kind.__name__}", None)
            if kind is ast.Constant and handler is ast.NodeVisitor.visit_Constant:
                handler = None  # only there for names removed in Python 3.8
            self._handlers[kind] = handler
        if handler is None:
            return self.generic_visit(node)
        return handler(self, node)

    def generic_visit(self, node: ast.AST) -> None:
        for child in child_nodes(node):
            self.visit(child)
