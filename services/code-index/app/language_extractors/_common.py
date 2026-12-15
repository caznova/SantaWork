"""Shared helpers for the grammar extractors (coordinates, identities)."""
from __future__ import annotations

EXACT = "exact"
CANDIDATE = "candidate"
UNRESOLVED = "unresolved"
MODULE = "<module>"

# Maximum DECLARATION nesting (namespace/type/member/module/impl/use-tree
# levels) walked by the recursive declaration visitors.  Bodies and
# expressions are walked iteratively (``walk_calls``) and are NOT limited.
# Real code nests a handful of levels; a file deeper than this is refused
# as a whole (explicit ``parse_error``, zero symbols/edges) - never
# truncated into partial rows and never allowed to raise RecursionError.
# Each counted level costs at most ~6 Python frames, so 100 levels stay well
# inside CPython's default 1000-frame limit even from a nested call stack.
MAX_DECL_NESTING = 100


class NestingLimitExceeded(Exception):
    """Declaration nesting exceeded ``MAX_DECL_NESTING`` (whole-file refusal)."""

    def __init__(self, line: int, col: int):
        super().__init__(line, col)
        self.line = line
        self.col = col

    def message(self) -> str:
        return (f"declaration nesting deeper than {MAX_DECL_NESTING} levels "
                f"(limit first exceeded at line {self.line} col {self.col}); "
                f"whole file refused: no symbols or edges extracted (no "
                f"partial rows, no truncation)")


class Ctx:
    """Per-file extraction state over ONE whole-file parse tree."""

    def __init__(self, path: str, text: str, parser):
        self.path = path
        self.data = text.encode("utf-8")
        self.tree = parser.parse(self.data)
        self.root = self.tree.root_node
        self.symbols: list[tuple] = []
        self.edges: list[tuple] = []
        self.depth = 0

    # -- bounded declaration recursion ---------------------------------
    def guarded(self, fn):
        """Wrap a recursive declaration visitor ``fn(node, ...)`` so every
        call counts one nesting level; exceeding ``MAX_DECL_NESTING`` raises
        ``NestingLimitExceeded`` (caught at the extraction boundary)."""
        def wrapper(node, *args, **kwargs):
            self.enter(node)
            try:
                return fn(node, *args, **kwargs)
            finally:
                self.depth -= 1
        return wrapper

    def enter(self, node) -> None:
        self.depth += 1
        if self.depth > MAX_DECL_NESTING:
            line = node.start_point[0] + 1
            col = self._char_col(node.start_point[1], node.start_byte)
            raise NestingLimitExceeded(line, col)

    # -- text / coordinates -------------------------------------------
    def src(self, node) -> str:
        if node is None:
            return ""
        return self.data[node.start_byte:node.end_byte].decode("utf-8", "replace")

    def _char_col(self, byte_col: int, byte_offset: int) -> int:
        line_start = self.data.rfind(b"\n", 0, byte_offset) + 1
        return len(self.data[line_start:line_start + byte_col].decode(
            "utf-8", "replace"))

    def pos(self, node):
        """(line, col, end_line, end_col): 1-based lines, 0-based code-point
        columns, exclusive end; absolute within the whole file."""
        return (node.start_point[0] + 1,
                self._char_col(node.start_point[1], node.start_byte),
                node.end_point[0] + 1,
                self._char_col(node.end_point[1], node.end_byte))

    # -- rows -----------------------------------------------------------
    def identity(self, scope, name, kind, line, col) -> str:
        return f"{self.path}::{scope}::{kind}::{name}@{line}:{col}"

    def add_symbol(self, node, name: str, kind: str, scope: str) -> str:
        sl, sc, el, ec = self.pos(node)
        ident = self.identity(scope, name, kind, sl, sc)
        self.symbols.append((ident, name, kind, scope, sl, sc, el, ec))
        return ident

    def add_edge(self, owner, kind, target, alias, resolution, node,
                 detail="") -> None:
        sl, sc, _, _ = self.pos(node)
        self.edges.append((owner, kind, target, alias, resolution, sl, sc,
                           detail))

    def errors(self) -> dict:
        if not self.root.has_error:
            return {}
        first = _first_error(self.root)
        where = ""
        if first is not None:
            l, c, _, _ = self.pos(first)
            where = (f" (first {'missing' if first.is_missing else 'error'} "
                     f"node at line {l} col {c})")
        return {"parse_error": "tree-sitter reported syntax errors" + where}


def _first_error(node):
    stack = [node]
    while stack:
        n = stack.pop()
        if n.is_error or n.is_missing:
            return n
        if n.has_error:
            stack.extend(reversed(n.children))
    return None


def qualify(scope: str, name: str) -> str:
    return name if scope == MODULE else f"{scope}.{name}"


def walk_calls(node, visit):
    """Iterative pre-order walk calling ``visit(node)``; when ``visit``
    returns True the node's children are NOT descended into."""
    stack = [node]
    while stack:
        n = stack.pop()
        if visit(n):
            continue
        stack.extend(reversed(n.named_children))
