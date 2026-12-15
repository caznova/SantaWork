"""SQLite-backed structural (AST) code index with independent publication.

Design contract
---------------
* Two INDEPENDENT freshness heads per (project, worktree):
  ``structural`` and ``semantic``.  A structural snapshot is published as
  soon as the files are parsed and validated; it never waits for, and is
  never overwritten by, embedding work.
* Monotonic ``seq`` supersession: a publication carrying a sequence lower
  than the currently published head is REJECTED, so a slow generation g1
  finishing after g2 cannot resurrect obsolete data.
* Concurrency: every thread gets its own SQLite connection (WAL), so
  readers never block behind a writer and the object is safe to share
  between the HTTP server threads and the ingest thread.
* Incremental parse cache keyed by (language, source sha256): an unchanged
  file is never re-parsed, and a rename/delete invalidates the snapshot
  rows because publication is a full atomic swap of the generation rows.
* Resolution honesty: only a call whose root name is bound, in scope, to
  an absolute import (or a definition in the same file) is labelled
  ``exact``.  Dotted suffixes, relative imports, shadowed names and
  member/dynamic calls are ``candidate`` or ``unresolved`` - never
  ``exact``.  Nothing here fabricates a resolution.

Languages: Python via the stdlib ``ast``; TypeScript / TSX / JavaScript via
tree-sitter; C# / Swift / Rust via their real tree-sitter grammars
(``language_extractors``, requires tree-sitter core >= 0.25 for the ABI15
grammar wheels).  A grammar that cannot be loaded is reported
``unavailable`` and its files get an explicit parse error - no lexical
heuristic is ever presented as AST precision.
"""
from __future__ import annotations

import ast
import hashlib
import itertools
import json
import os
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

try:                                   # imported as ``server.structural``
    from . import language_extractors as _LX
except ImportError:                    # imported top-level (server/ on path)
    import language_extractors as _LX

PY_EXTENSIONS = {".py"}
TS_EXTENSIONS = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}
# C# / Swift / Rust: real tree-sitter grammars (language_extractors).
GRAMMAR_EXTENSIONS = set(_LX.EXTENSIONS)
GRAMMAR_LANGUAGES = set(_LX.EXTENSIONS.values())

EXACT = "exact"
CANDIDATE = "candidate"
UNRESOLVED = "unresolved"

_SEQ = itertools.count(1)


def next_seq() -> int:
    """Process-monotonic publication sequence (ingest order)."""
    return next(_SEQ)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# Explicit MAXIMUM-FILE-SIZE policy for the structural parser.
#
# A source file is ALWAYS parsed as ONE whole program (full syntax, scope
# and absolute coordinates).  There is deliberately no line/byte fragment
# parser: arbitrary fragments of a file are not independent Python/TS
# programs (lost scope, broken multiline syntax, re-based line numbers,
# identity collisions).  A file larger than this bound is REFUSED with an
# explicit per-file parse error (its content row is still mirrored, no
# symbol/edge rows are produced) and counted honestly - never truncated,
# never sliced, never silently skipped.  Ingest already rejects files above
# indexer.MAX_FILE_BYTES (1.5 MB) with 413, so in production this bound is
# only reachable through a raised ingest limit; it is the parser's own
# fail-closed contract, not a duplicate of the ingest check.
MAX_FILE_PARSE_BYTES = 8 * 1024 * 1024


def file_parse_refusal(nbytes: int) -> str | None:
    """Return the explicit refusal message for a file of ``nbytes`` bytes
    when it exceeds the max-file-size policy, else None."""
    limit = int(MAX_FILE_PARSE_BYTES)
    if nbytes > limit:
        return (f"refused by max_file_parse_bytes policy: {nbytes} bytes > "
                f"{limit} (whole-file parse only; no fragment parsing)")
    return None


class Superseded(Exception):
    """Raised when an obsolete publication tries to overwrite a newer head."""


class ScopeConflict(Exception):
    """Raised when a publication claims a scope owned by another source.

    ``source_instance`` is authoritative: once a (project, worktree) head
    carries a source instance, a publication from a DIFFERENT instance is
    refused instead of silently interleaving two machines' snapshots.
    """


# --------------------------------------------------------------------------
# tree-sitter loading (real AST only; never a lexical fallback in disguise)
# --------------------------------------------------------------------------

class _TS:
    def __init__(self):
        from tree_sitter import Language, Parser  # noqa: F401
        import tree_sitter_typescript as ts_ts
        self.Parser = Parser
        self.tsx = Language(ts_ts.language_tsx())
        self.typescript = Language(ts_ts.language_typescript())
        try:
            import tree_sitter_javascript as ts_js
            self.javascript = Language(ts_js.language())
        except Exception:
            # TSX grammar is a superset of JS and parses .js correctly.
            self.javascript = self.tsx
        self._local = threading.local()

    def parser(self, language: str):
        p = getattr(self._local, "parser", None)
        if p is None:
            p = self.Parser()
            self._local.parser = p
        p.language = {"tsx": self.tsx, "typescript": self.typescript}.get(
            language, self.javascript)
        return p


def _load_ts():
    try:
        return _TS()
    except Exception as exc:  # pragma: no cover - dependency presence is asserted in tests
        return exc


_TS_ENGINE = _load_ts()


# --------------------------------------------------------------------------
# Python extraction
# --------------------------------------------------------------------------

class _PyScope:
    __slots__ = ("names", "parent", "label")

    def __init__(self, label: str, parent: "_PyScope | None" = None):
        self.label = label
        self.parent = parent
        self.names: dict[str, tuple[str, str]] = {}   # name -> (binding_kind, target)

    def bind(self, name: str, kind: str, target: str = "") -> None:
        self.names[name] = (kind, target)

    def lookup(self, name: str):
        scope = self
        while scope is not None:
            if name in scope.names:
                return scope.names[name]
            scope = scope.parent
        return None


def extract_python(path: str, text: str):
    """Return (symbols, edges) for a Python source file.

    symbols: (identity, name, kind, scope, line, col, end_line, end_col)
    edges:   (source_identity, edge_kind, target, alias, resolution, line, col, detail)
    """
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return [], [], {"parse_error": f"{exc.msg} at line {exc.lineno}"}

    symbols: list[tuple] = []
    edges: list[tuple] = []

    def identity(scope: str, name: str, kind: str, line: int,
                 col: int) -> str:
        # Occurrence-exact: line AND column, so two definitions on one
        # line can never share an identity (research probe 6).
        return f"{path}::{scope}::{kind}::{name}@{line}:{col}"

    def dotted(node):
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            base = dotted(node.value)
            return f"{base}.{node.attr}" if base else None
        return None

    def bind_target(scope: _PyScope, node) -> None:
        """Any local rebinding shadows an import of the same name."""
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                scope.bind(sub.id, "assignment")
            elif isinstance(sub, (ast.arg,)):
                scope.bind(sub.arg, "parameter")

    def handle_call(call: ast.Call, scope: _PyScope, owner: str | None) -> None:
        name = dotted(call.func)
        if name is None:
            edges.append((owner, "call", "<dynamic>", None, UNRESOLVED,
                          call.lineno, call.col_offset, "non-name callee"))
            return
        parts = name.split(".")
        root, suffix = parts[0], parts[1:]
        binding = scope.lookup(root)
        if binding is None:
            edges.append((owner, "call", name, None, UNRESOLVED,
                          call.lineno, call.col_offset, "unbound root name"))
            return
        kind, target = binding
        if kind == "import_absolute":
            full = ".".join([target] + suffix)
            # A dotted suffix on an imported module cannot be proven here:
            # it is an attribute of a module we did not parse.
            res = EXACT if not suffix else CANDIDATE
            detail = "" if not suffix else "dotted attribute on imported name"
            edges.append((owner, "call", full, root, res,
                          call.lineno, call.col_offset, detail))
        elif kind == "import_relative":
            full = ".".join([target] + suffix)
            edges.append((owner, "call", full, root, CANDIDATE,
                          call.lineno, call.col_offset,
                          "relative import: package root unknown to the parser"))
        elif kind == "local_def":
            full = ".".join([target] + suffix)
            edges.append((owner, "call", full, root,
                          EXACT if not suffix else CANDIDATE,
                          call.lineno, call.col_offset,
                          "" if not suffix else "attribute of local definition"))
        else:
            edges.append((owner, "call", name, root, UNRESOLVED,
                          call.lineno, call.col_offset,
                          f"name shadowed by {kind} before the call"))

    def visit_expr(node, scope: _PyScope, owner: str | None) -> None:
        """Walk ANY expression position for calls (return/assign/if/args/...)."""
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                handle_call(sub, scope, owner)

    def visit_body(body, scope: _PyScope, owner: str | None) -> None:
        # Pre-pass: names defined anywhere in this block are visible to it.
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                q = node.name if scope.label == "<module>" else f"{scope.label}.{node.name}"
                scope.bind(node.name, "local_def", q)
        for node in body:
            if isinstance(node, ast.Import):
                for item in node.names:
                    alias = item.asname or item.name.split(".")[0]
                    target = item.name if item.asname else item.name.split(".")[0]
                    scope.bind(alias, "import_absolute", target)
                    edges.append((owner, "import", item.name, alias, EXACT,
                                  node.lineno, node.col_offset, ""))
            elif isinstance(node, ast.ImportFrom):
                level = node.level or 0
                module = node.module or ""
                for item in node.names:
                    alias = item.asname or item.name
                    if level:
                        target = "." * level + (f"{module}.{item.name}" if module else item.name)
                        scope.bind(alias, "import_relative", target)
                        edges.append((owner, "import", target, alias, CANDIDATE,
                                      node.lineno, node.col_offset,
                                      f"relative import level={level}"))
                    else:
                        target = f"{module}.{item.name}".strip(".")
                        scope.bind(alias, "import_absolute", target)
                        edges.append((owner, "import", target, alias, EXACT,
                                      node.lineno, node.col_offset, ""))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                kind = "class" if isinstance(node, ast.ClassDef) else "function"
                qual = node.name if scope.label == "<module>" else f"{scope.label}.{node.name}"
                ident = identity(scope.label, node.name, kind, node.lineno,
                                 node.col_offset)
                symbols.append((ident, node.name, kind, scope.label, node.lineno,
                                node.col_offset, getattr(node, "end_lineno", node.lineno),
                                getattr(node, "end_col_offset", node.col_offset)))
                for dec in node.decorator_list:
                    visit_expr(dec, scope, owner)
                inner = _PyScope(qual, scope)
                if not isinstance(node, ast.ClassDef):
                    for a in (list(node.args.posonlyargs) + list(node.args.args)
                              + list(node.args.kwonlyargs)):
                        inner.bind(a.arg, "parameter")
                    for a in (node.args.vararg, node.args.kwarg):
                        if a is not None:
                            inner.bind(a.arg, "parameter")
                visit_body(node.body, inner, ident)
            else:
                # Statement that may contain calls anywhere, and may rebind
                # names (shadowing an import for the REST of the scope).
                if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign,
                                     ast.For, ast.AsyncFor, ast.With, ast.AsyncWith)):
                    visit_expr(node, scope, owner)
                    bind_target(scope, node)
                elif isinstance(node, (ast.If, ast.While, ast.Try)):
                    visit_expr_shallow(node, scope, owner)
                    for attr in ("body", "orelse", "finalbody"):
                        visit_body(getattr(node, attr, []) or [], scope, owner)
                    for h in getattr(node, "handlers", []) or []:
                        visit_body(h.body, scope, owner)
                else:
                    visit_expr(node, scope, owner)

    def visit_expr_shallow(node, scope, owner):
        """Calls in the test/condition part only; bodies recurse separately."""
        for field in ("test", "items", "iter"):
            val = getattr(node, field, None)
            if val is None:
                continue
            for item in (val if isinstance(val, list) else [val]):
                visit_expr(item, scope, owner)

    module = _PyScope("<module>")
    visit_body(tree.body, module, None)
    return symbols, edges, {}


# --------------------------------------------------------------------------
# TypeScript / TSX / JavaScript extraction (tree-sitter, real AST)
# --------------------------------------------------------------------------

_TS_DEF_TYPES = {
    "function_declaration": "function",
    "generator_function_declaration": "function",
    "class_declaration": "class",
    "abstract_class_declaration": "class",
    "interface_declaration": "interface",
    "type_alias_declaration": "type",
    "enum_declaration": "enum",
    "method_definition": "method",
}


def extract_typescript(path: str, text: str, language: str):
    if isinstance(_TS_ENGINE, Exception):
        raise RuntimeError(f"tree-sitter unavailable: {_TS_ENGINE}")
    data = text.encode("utf-8")
    root = _TS_ENGINE.parser(language).parse(data).root_node

    symbols: list[tuple] = []
    edges: list[tuple] = []
    imports: dict[str, tuple[str, str]] = {}   # local name -> (module, kind)
    locals_defined: dict[str, str] = {}
    # Lexical shadow stack (research probe 9): names bound by a parameter,
    # a local const/let/var, a nested function/class or a catch clause
    # INSIDE the current function chain shadow a module-level import for
    # calls in that chain.  A shadowed call is NOT labelled exact - "unknown
    # is better than an invented target".  This is syntax binding only, no
    # compiler resolution is claimed.
    shadow_stack: list[dict[str, str]] = []

    def shadowed_by(name: str) -> str | None:
        for frame in reversed(shadow_stack):
            if name in frame:
                return frame[name]
        return None

    def bind_pattern(frame: dict[str, str], node, how: str) -> None:
        """Bind every identifier introduced by a (possibly destructuring)
        parameter or declarator pattern."""
        if node is None:
            return
        if node.type in ("identifier", "shorthand_property_identifier_pattern"):
            frame[src(node)] = how
            return
        if node.type in ("required_parameter", "optional_parameter",
                         "rest_pattern", "assignment_pattern",
                         "pair_pattern", "object_pattern", "array_pattern",
                         "variable_declarator", "catch_clause"):
            for child in node.named_children:
                if child.type in ("type_annotation",) or \
                        (node.type == "assignment_pattern" and
                         child is node.child_by_field_name("right")) or \
                        (node.type == "variable_declarator" and
                         child is node.child_by_field_name("value")) or \
                        (node.type == "catch_clause" and
                         child is node.child_by_field_name("body")):
                    continue
                bind_pattern(frame, child, how)

    def function_frame(node) -> dict[str, str]:
        """Bindings visible inside a function-like node's body: its
        parameters plus every declaration hoisted in its body block."""
        frame: dict[str, str] = {}
        params = node.child_by_field_name("parameters")
        if params is not None:
            for p in params.named_children:
                bind_pattern(frame, p, "parameter")
        elif node.type == "arrow_function":
            single = node.child_by_field_name("parameter")
            bind_pattern(frame, single, "parameter")
        body = node.child_by_field_name("body")
        if body is not None and body.type == "statement_block":
            collect_block_bindings(frame, body)
        return frame

    def collect_block_bindings(frame: dict[str, str], block) -> None:
        """Declarations directly in a block (and nested plain blocks) that
        shadow outer names for the whole function: const/let/var, nested
        function/class declarations."""
        for st in block.named_children:
            t = st.type
            if t in ("lexical_declaration", "variable_declaration"):
                for decl in st.named_children:
                    if decl.type == "variable_declarator":
                        bind_pattern(frame, decl.child_by_field_name("name"),
                                     "local declaration")
            elif t in ("function_declaration", "class_declaration",
                       "generator_function_declaration",
                       "abstract_class_declaration"):
                nm = st.child_by_field_name("name")
                if nm is not None:
                    frame[src(nm)] = "local declaration"
            elif t in ("statement_block", "if_statement", "for_statement",
                       "for_in_statement", "while_statement",
                       "try_statement", "switch_statement"):
                # var hoists; let/const are block-scoped but still shadow
                # the import for calls inside that block - conservative:
                # treat as shadowing for the enclosing function.
                collect_block_bindings(frame, st)
            elif t == "catch_clause":
                bind_pattern(frame, st, "catch parameter")
                b = st.child_by_field_name("body")
                if b is not None:
                    collect_block_bindings(frame, b)

    def src(node) -> str:
        return data[node.start_byte:node.end_byte].decode("utf-8", "replace")

    def pos(node):
        # tree-sitter points are (row, BYTE column). Convert to CHARACTER
        # columns so a multibyte character earlier on the line does not skew
        # the reported column (read_source consistency depends on it).
        def char_col(byte_point, byte_offset):
            line_start = data.rfind(b"\n", 0, byte_offset) + 1
            return len(data[line_start:line_start + byte_point].decode(
                "utf-8", "replace"))
        sb, eb = node.start_byte, node.end_byte
        return (node.start_point[0] + 1, char_col(node.start_point[1], sb),
                node.end_point[0] + 1, char_col(node.end_point[1], eb))

    def identity(scope: str, name: str, kind: str, line: int,
                 col: int) -> str:
        # Occurrence-exact: line AND column (research probe 6).
        return f"{path}::{scope}::{kind}::{name}@{line}:{col}"

    def add_symbol(node, name, kind, scope):
        sl, sc, el, ec = pos(node)
        ident = identity(scope, name, kind, sl, sc)
        symbols.append((ident, name, kind, scope, sl, sc, el, ec))
        return ident

    def collect_imports(node):
        source = node.child_by_field_name("source")
        module = src(source).strip("'\"`") if source else ""
        for child in node.named_children:
            if child.type != "import_clause":
                continue
            for part in child.named_children:
                if part.type == "identifier":            # default import
                    imports[src(part)] = (f"{module}:default", "default")
                elif part.type == "namespace_import":
                    for n in part.named_children:
                        imports[src(n)] = (f"{module}:*", "namespace")
                elif part.type == "named_imports":
                    for spec in part.named_children:
                        if spec.type != "import_specifier":
                            continue
                        nm = spec.child_by_field_name("name")
                        al = spec.child_by_field_name("alias")
                        orig = src(nm) if nm else ""
                        local = src(al) if al else orig
                        imports[local] = (f"{module}:{orig}", "named")
        sl, sc, _, _ = pos(node)
        for local, (target, kind) in list(imports.items()):
            pass
        return module, node

    def handle_call(node, scope, owner):
        fn = node.child_by_field_name("function")
        if fn is None:
            return
        sl, sc, _, _ = pos(node)
        if fn.type == "identifier":
            name = src(fn)
            shadow = shadowed_by(name)
            if shadow is not None and (name in imports or
                                       name in locals_defined):
                edges.append((owner, "call", name, name, UNRESOLVED, sl, sc,
                              f"name shadowed by {shadow} before the call"))
            elif name in imports:
                target, _k = imports[name]
                edges.append((owner, "call", target, name, EXACT, sl, sc, ""))
            elif name in locals_defined:
                edges.append((owner, "call", locals_defined[name], name, EXACT,
                              sl, sc, "local definition in the same file"))
            else:
                edges.append((owner, "call", name, name, UNRESOLVED, sl, sc,
                              "unbound identifier"))
        elif fn.type == "member_expression":
            obj = fn.child_by_field_name("object")
            prop = fn.child_by_field_name("property")
            full = src(fn)
            root_name = src(obj) if obj is not None and obj.type == "identifier" else None
            if root_name and root_name in imports and \
                    shadowed_by(root_name) is None:
                target, kind = imports[root_name]
                res = CANDIDATE
                detail = "member call on imported binding"
                edges.append((owner, "call",
                              f"{target}.{src(prop)}" if prop is not None else target,
                              root_name, res, sl, sc, detail))
            else:
                edges.append((owner, "call", full, root_name, CANDIDATE, sl, sc,
                              "member/dynamic call; receiver type not inferred"))
        else:
            edges.append((owner, "call", src(fn)[:120], None, UNRESOLVED, sl, sc,
                          "computed callee"))

    def walk(node, scope="<module>", owner=None):
        t = node.type
        if t == "import_statement":
            module, _ = collect_imports(node)
            sl, sc, _, _ = pos(node)
            for local, (target, kind) in imports.items():
                if target.startswith(module + ":"):
                    edges.append((owner, "import", target, local, EXACT, sl, sc, kind))
            return
        if t == "call_expression":
            handle_call(node, scope, owner)
            for child in node.named_children:
                walk(child, scope, owner)
            return
        if t in _TS_DEF_TYPES:
            named = node.child_by_field_name("name")
            if named is not None:
                name = src(named)
                kind = _TS_DEF_TYPES[t]
                ident = add_symbol(node, name, kind, scope)
                if scope == "<module>" and kind in ("function", "class"):
                    locals_defined[name] = name
                body_scope = f"{scope}.{name}" if scope != "<module>" else name
                body = node.child_by_field_name("body")
                is_fn = t in ("function_declaration",
                              "generator_function_declaration",
                              "method_definition")
                if is_fn:
                    shadow_stack.append(function_frame(node))
                try:
                    if body is not None:
                        for child in body.named_children:
                            walk(child, body_scope, ident)
                    else:
                        for child in node.named_children:
                            if child is not named:
                                walk(child, body_scope, ident)
                finally:
                    if is_fn:
                        shadow_stack.pop()
                return
        if t == "class_body":
            for child in node.named_children:
                walk(child, scope, owner)
            return
        if t == "variable_declarator":
            named = node.child_by_field_name("name")
            value = node.child_by_field_name("value")
            if named is not None and value is not None and value.type in (
                    "arrow_function", "function_expression", "function"):
                name = src(named)
                ident = add_symbol(node, name, "function", scope)
                if scope == "<module>":
                    locals_defined[name] = name
                body_scope = f"{scope}.{name}" if scope != "<module>" else name
                shadow_stack.append(function_frame(value))
                try:
                    for child in value.named_children:
                        walk(child, body_scope, ident)
                finally:
                    shadow_stack.pop()
                return
        if t in ("arrow_function", "function_expression", "function"):
            # Anonymous function-like value (callback, IIFE): its own
            # parameters/locals shadow imports for calls inside it.
            shadow_stack.append(function_frame(node))
            try:
                for child in node.named_children:
                    walk(child, scope, owner)
            finally:
                shadow_stack.pop()
            return
        for child in node.named_children:
            walk(child, scope, owner)

    walk(root)
    errors = {}
    if root.has_error:
        errors["parse_error"] = "tree-sitter reported syntax errors"
    return symbols, edges, errors


# --------------------------------------------------------------------------
# Index
# --------------------------------------------------------------------------

SCHEMA_VERSION = 2

# EXTRACTION VERSION — bumped whenever the EXTRACTOR's output format changes
# in a way that is invisible to the schema and to content hashes, so a plain
# cache clear would NOT fix it.  Current bump reasons:
#   v2: symbol identity gained the column  (`...@line` -> `...@line:col`) and
#       TypeScript block-scope shadowing changed scope strings.
#   v3: C# / Swift / Rust gained real tree-sitter extraction.  Rows of
#       UNCHANGED .cs/.swift/.rs files were stored with language 'text' and
#       no symbols/edges, so they must be re-extracted (and their
#       files.language corrected) - a delta publish never touches them.
# Because delta publication only re-parses files whose CONTENT changed, and
# parse_cache payloads are keyed by (language, source_hash, path), rows for
# unchanged files would keep OLD-format identities indefinitely.  On startup
# a version mismatch therefore triggers an explicit, transactional, in-place
# RE-EXTRACTION of every live row from the accepted per-file content already
# stored in `files` (revalidated against its stored sha256), plus a
# parse_cache purge.  Durable heads (generation/seq/meta = source ownership,
# branch, base_commit) and the semantic head linkage are NOT touched, so
# semantic generation pointers stay consistent with structural ones.
EXTRACTION_VERSION = 3
# schema_meta keys binding an extraction migration cycle to its original
# backup (see StructuralIndex._original_extraction_backup).
_XBACKUP_ID = "extraction_backup_cycle"
_XPARTIAL = "extraction_partial"

# Schema v2 (delta publication)
# ------------------------------
# Row identity is the LIVE SCOPE (project, worktree, path) - not the
# generation.  A publication rewrites only the rows of files whose content
# hash actually changed, plus the rows of deleted files; untouched files keep
# their existing rows byte-for-byte and are still served by the new snapshot.
# The ``generation`` column therefore becomes row PROVENANCE ("the generation
# in which this file's content last changed"), never a read filter: reads
# select by live scope and report the CURRENT head generation, so an old
# provenance value can never hide a live row.
_SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS schema_meta (
  key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS heads (
  project TEXT NOT NULL, worktree TEXT NOT NULL, head TEXT NOT NULL,
  generation TEXT NOT NULL, seq INTEGER NOT NULL, published REAL NOT NULL,
  meta TEXT NOT NULL DEFAULT '{}',
  PRIMARY KEY(project, worktree, head)
);
CREATE TABLE IF NOT EXISTS files (
  project TEXT NOT NULL, worktree TEXT NOT NULL, generation TEXT NOT NULL,
  path TEXT NOT NULL, sha256 TEXT NOT NULL, language TEXT NOT NULL,
  content TEXT NOT NULL,
  PRIMARY KEY(project, worktree, path)
);
CREATE TABLE IF NOT EXISTS symbols (
  project TEXT NOT NULL, worktree TEXT NOT NULL, generation TEXT NOT NULL,
  identity TEXT NOT NULL, path TEXT NOT NULL, name TEXT NOT NULL,
  kind TEXT NOT NULL, scope TEXT NOT NULL, language TEXT NOT NULL,
  line INTEGER NOT NULL, col INTEGER NOT NULL,
  end_line INTEGER NOT NULL, end_col INTEGER NOT NULL,
  source_hash TEXT NOT NULL,
  PRIMARY KEY(project, worktree, identity)
);
CREATE TABLE IF NOT EXISTS edges (
  project TEXT NOT NULL, worktree TEXT NOT NULL, generation TEXT NOT NULL,
  path TEXT NOT NULL, source_identity TEXT, edge_kind TEXT NOT NULL,
  target TEXT NOT NULL, alias TEXT, resolution TEXT NOT NULL,
  line INTEGER NOT NULL, col INTEGER NOT NULL, detail TEXT NOT NULL DEFAULT '',
  source_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS parse_cache (
  language TEXT NOT NULL, source_hash TEXT NOT NULL, path TEXT NOT NULL,
  payload TEXT NOT NULL, created REAL NOT NULL,
  PRIMARY KEY(language, source_hash, path)
);
CREATE INDEX IF NOT EXISTS symbols_name ON symbols(project, worktree, name);
CREATE INDEX IF NOT EXISTS symbols_path ON symbols(project, worktree, path);
CREATE INDEX IF NOT EXISTS edges_target ON edges(project, worktree, target);
CREATE INDEX IF NOT EXISTS edges_path ON edges(project, worktree, path);
"""


class StructuralIndex:
    """Structural snapshot store with two independent freshness heads."""

    def __init__(self, path: Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._write_lock = threading.RLock()
        self._local = threading.local()
        self.parse_cache_hits = 0
        self.parse_cache_misses = 0
        # Delta publication counters (process-lifetime, reported in status()).
        self.files_unchanged = 0
        self.files_reparsed = 0
        self.files_deleted = 0
        self.noop_publishes = 0
        # Honest oversized-file accounting for publish_sliced(): whole-file
        # exclusive parses and max-file-size refusals (process lifetime).
        self.oversized_exclusive_parses = 0
        self.oversized_refused = 0
        self.migration = self._migrate_if_needed()
        with self._conn() as db:
            db.executescript(_SCHEMA)
            db.execute("INSERT OR REPLACE INTO schema_meta VALUES('version',?)",
                       (str(SCHEMA_VERSION),))
        self.extraction_migration = self._reextract_if_needed()

    def delete_scope(self, project: str, worktree: str) -> None:
        """Remove only this project's live rows; the parse cache is shared."""
        with self._write_lock:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                for table in ("heads", "files", "symbols", "edges"):
                    db.execute(f"DELETE FROM {table} WHERE project=? AND worktree=?",
                               (project, worktree))
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise

    # ---------------- connections ----------------
    def _conn(self) -> sqlite3.Connection:
        db = getattr(self._local, "db", None)
        if db is None:
            db = sqlite3.connect(str(self.path), timeout=30.0,
                                 isolation_level=None)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA busy_timeout=30000")
            db.execute("PRAGMA foreign_keys=ON")
            self._local.db = db
        return db

    # ---------------- pinned reader snapshot ----------------
    @contextmanager
    def pinned(self):
        """Read transaction pinning head AND rows to one consistent state.

        Every read helper below routes through this, so a query can never
        observe the head of generation g2 together with the rows of g1 (or
        vice versa) while a delta publication commits concurrently.  Nested
        use inside an already-pinned block reuses the outer transaction.
        """
        depth = getattr(self._local, "pin_depth", 0)
        db = self._conn()
        if depth:
            self._local.pin_depth = depth + 1
            try:
                yield db
            finally:
                self._local.pin_depth -= 1
            return
        if db.in_transaction:            # inside a writer transaction
            yield db
            return
        db.execute("BEGIN DEFERRED")
        self._local.pin_depth = 1
        try:
            yield db
        finally:
            self._local.pin_depth = 0
            try:
                db.execute("COMMIT")
            except sqlite3.OperationalError:    # pragma: no cover
                db.execute("ROLLBACK")

    # ---------------- schema migration (v1 -> v2) ----------------
    def _legacy_v1(self, db) -> bool:
        row = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='files'"
        ).fetchone()
        if row is None or not row[0]:
            return False                        # fresh database
        ver = None
        try:
            v = db.execute(
                "SELECT value FROM schema_meta WHERE key='version'").fetchone()
            ver = int(v[0]) if v else None
        except sqlite3.OperationalError:
            ver = None
        if ver is not None and ver >= SCHEMA_VERSION:
            return False
        sql = " ".join(row[0].split())
        return "PRIMARY KEY(project, worktree, generation, path)" in sql

    def _migrate_if_needed(self) -> dict:
        """Migrate an existing v1 structural DB in place, fail closed.

        Legacy rows are generation-scoped; only the rows of the CURRENT
        published structural head per scope are live, so exactly those are
        carried over.  A byte copy of the database is taken first and the
        original is restored if anything fails, so a failed migration leaves
        the service on the untouched v1 database rather than a half state.
        """
        if not self.path.exists():
            return {"migrated": False, "reason": "fresh database"}
        db = self._conn()
        if not self._legacy_v1(db):
            return {"migrated": False, "reason": "already v2 or fresh"}
        backup = self.path.with_name(self.path.name + ".v1-backup")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        shutil.copy2(self.path, backup)
        try:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS schema_meta "
                       "(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            live = db.execute(
                "SELECT project, worktree, generation FROM heads "
                "WHERE head='structural'").fetchall()
            keep = [(r["project"], r["worktree"], r["generation"]) for r in live]
            stats = {}
            for table, cols, pk in (
                ("files",
                 "project,worktree,generation,path,sha256,language,content",
                 "PRIMARY KEY(project, worktree, path)"),
                ("symbols",
                 "project,worktree,generation,identity,path,name,kind,scope,"
                 "language,line,col,end_line,end_col,source_hash",
                 "PRIMARY KEY(project, worktree, identity)"),
            ):
                ddl = db.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                    (table,)).fetchone()[0]
                new_ddl = " ".join(ddl.split()).replace(
                    f"PRIMARY KEY(project, worktree, generation, "
                    f"{'path' if table == 'files' else 'identity'})", pk
                ).replace(f"TABLE {table}", f"TABLE {table}__v2", 1)
                db.execute(new_ddl)
                n = 0
                for project, worktree, gen in keep:
                    cur = db.execute(
                        f"INSERT OR REPLACE INTO {table}__v2 ({cols}) "
                        f"SELECT {cols} FROM {table} WHERE project=? AND "
                        f"worktree=? AND generation=?",
                        (project, worktree, gen))
                    n += cur.rowcount if cur.rowcount > 0 else 0
                db.execute(f"DROP TABLE {table}")
                db.execute(f"ALTER TABLE {table}__v2 RENAME TO {table}")
                stats[table] = n
            # edges have no primary key: prune non-live generations in place.
            if keep:
                clause = " OR ".join(
                    ["(project=? AND worktree=? AND generation=?)"] * len(keep))
                params = [v for row in keep for v in row]
                db.execute(f"DELETE FROM edges WHERE NOT ({clause})", params)
            else:
                db.execute("DELETE FROM edges")
            stats["edges"] = db.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
            db.execute("INSERT OR REPLACE INTO schema_meta VALUES('version',?)",
                       (str(SCHEMA_VERSION),))
            db.execute("COMMIT")
        except Exception as exc:
            try:
                db.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass
            db.close()
            self._local.db = None
            for suffix in ("-wal", "-shm"):
                side = self.path.with_name(self.path.name + suffix)
                if side.exists():
                    side.unlink()
            shutil.copy2(backup, self.path)     # fail closed on the v1 database
            raise RuntimeError(
                f"structural schema migration failed and the original v1 "
                f"database was restored from {backup}: {exc}") from exc
        return {"migrated": True, "from": 1, "to": SCHEMA_VERSION,
                "backup": str(backup), "rows": stats,
                "scopes": [f"{p}/{w}" for p, w, _ in keep]}

    # ---------------- extraction-format migration ----------------
    def _reextract_if_needed(self) -> dict:
        """Force full re-extraction of every live row when the EXTRACTOR
        format changed (identity/scope), not just the schema.

        Why a cache clear is insufficient: delta publication re-parses only
        files whose CONTENT changed, so unchanged files would keep their
        old-format `symbols.identity` / `scope` rows forever, and
        `parse_cache` (keyed by source hash) would keep replaying the old
        payload.  This migration therefore:

        * purges `parse_cache` entirely (stale payloads for unchanged files),
        * re-parses EVERY live file of EVERY scope from the ACCEPTED content
          already stored in `files` — revalidated against its stored sha256,
          so nothing is trusted from mutable disk,
        * rewrites `symbols`/`edges` for those files inside ONE transaction,
        * leaves `heads` (generation, seq, published, meta = branch,
          base_commit, source_instance) byte-identical, so durable sequence,
          source ownership and the semantic-head linkage survive.

        A consistent byte snapshot is taken first and restored on any
        failure, so a failed migration leaves the previous database intact
        rather than a half-converted one.
        """
        db = self._conn()
        try:
            row = db.execute(
                "SELECT value FROM schema_meta WHERE key='extraction'"
            ).fetchone()
        except sqlite3.OperationalError:
            row = None
        cur_ver = int(row[0]) if row and str(row[0]).isdigit() else None
        live = db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        if cur_ver is not None and cur_ver >= EXTRACTION_VERSION:
            return {"migrated": False, "reason": "extraction format current",
                    "extraction_version": cur_ver}
        if live == 0:
            db.execute("INSERT OR REPLACE INTO schema_meta "
                       "VALUES('extraction',?)", (str(EXTRACTION_VERSION),))
            return {"migrated": False, "reason": "fresh database",
                    "extraction_version": EXTRACTION_VERSION}
        # Original pre-v3 rollback backup: created ONCE per migration cycle
        # and never overwritten by a retry (a retry after an incomplete run
        # starts from a PARTIALLY migrated database).  Rollback of THIS
        # attempt uses a separate per-attempt snapshot.
        backup = self._original_extraction_backup(db)
        db = self._conn()
        attempt = self._snapshot(db, self.path.with_name(
            f"{self.path.name}.extraction-v{EXTRACTION_VERSION}-attempt"))
        stats = {"files": 0, "scopes": [], "hash_mismatch": [],
                 "parse_errors": {}, "grammar_unavailable": {}}
        try:
            # PURGE THE PARSE CACHE FIRST, before anything is parsed.
            # parse_cache payloads are keyed by (language, source_hash, path)
            # and carry EXTRACTOR OUTPUT, so parsing with a warm cache would
            # simply replay the OLD-format symbols and the migration would
            # silently rewrite the rows with exactly what was already there.
            db.execute("DELETE FROM parse_cache")
            rows = db.execute(
                "SELECT project, worktree, generation, path, sha256, content "
                "FROM files ORDER BY project, worktree, path").fetchall()
            parsed = []
            for r in rows:
                # Revalidate the accepted content before trusting it.
                if sha256_text(r["content"]) != r["sha256"]:
                    stats["hash_mismatch"].append(
                        f"{r['project']}/{r['worktree']}:{r['path']}")
                    continue
                language = self.language_of(r["path"])
                if language in GRAMMAR_LANGUAGES and \
                        not _LX.ENGINE.available(language):
                    # Grammar missing in THIS environment: leave the row
                    # untouched and do NOT stamp the new version, so the
                    # re-extraction is retried once the grammar loads.
                    stats["grammar_unavailable"].setdefault(
                        language, []).append(r["path"])
                    continue
                symbols, edges, err, language, sha = self.parse_file(
                    r["path"], r["content"])
                if err.get("parse_error"):
                    stats["parse_errors"][r["path"]] = err["parse_error"]
                parsed.append((r["project"], r["worktree"], r["generation"],
                               r["path"], sha, language, symbols, edges))
            if stats["hash_mismatch"]:
                raise RuntimeError(
                    f"{len(stats['hash_mismatch'])} stored file rows do not "
                    f"match their recorded sha256; refusing to re-extract "
                    f"from unverified content "
                    f"(first: {stats['hash_mismatch'][0]})")
            with self._write_lock:
                db.execute("BEGIN IMMEDIATE")
                db.execute("DELETE FROM parse_cache")
                for project, worktree, generation, path, sha, language, \
                        symbols, edges in parsed:
                    # The language classification itself may have changed
                    # (e.g. .cs/.rs were 'text' before v3); content and
                    # sha256 are left untouched so delta hashes stay valid.
                    db.execute(
                        "UPDATE files SET language=? WHERE project=? AND "
                        "worktree=? AND path=? AND sha256=?",
                        (language, project, worktree, path, sha))
                    for table in ("symbols", "edges"):
                        db.execute(
                            f"DELETE FROM {table} WHERE project=? AND "
                            f"worktree=? AND path=?",
                            (project, worktree, path))
                    for ident, name, kind, scope, line, col, eline, ecol in \
                            symbols:
                        db.execute(
                            "INSERT OR REPLACE INTO symbols "
                            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (project, worktree, generation, ident, path,
                             name, kind, scope, language, line, col,
                             eline, ecol, sha))
                    for owner, kind, target, alias, resolution, line, col, \
                            detail in edges:
                        db.execute(
                            "INSERT INTO edges VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (project, worktree, generation, path, owner,
                             kind, target, alias, resolution, line, col,
                             detail or "", sha))
                    stats["files"] += 1
                    label = f"{project}/{worktree}"
                    if label not in stats["scopes"]:
                        stats["scopes"].append(label)
                if not stats["grammar_unavailable"]:
                    db.execute("INSERT OR REPLACE INTO schema_meta "
                               "VALUES('extraction',?)",
                               (str(EXTRACTION_VERSION),))
                    # Cycle complete: the backup stays on disk as the
                    # rollback artifact but no longer binds future cycles.
                    db.execute("DELETE FROM schema_meta WHERE key IN "
                               "(?, ?)", (_XBACKUP_ID, _XPARTIAL))
                else:
                    # Rows of this DB are now (partly) v3: from here on the
                    # live DB is NOT a valid pre-v3 original, so a lost
                    # original backup must fail closed, never be re-taken.
                    db.execute("INSERT OR REPLACE INTO schema_meta "
                               "VALUES(?, '1')", (_XPARTIAL,))
                db.execute("COMMIT")
        except Exception as exc:
            try:
                db.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass
            db.close()
            self._local.db = None
            self._restore_snapshot(attempt)     # fail closed on the old DB
            raise RuntimeError(
                f"structural extraction migration to v{EXTRACTION_VERSION} "
                f"failed and the previous database was restored from "
                f"{attempt} (original pre-v{EXTRACTION_VERSION} backup "
                f"preserved at {backup}): {exc}") from exc
        attempt.unlink(missing_ok=True)
        # Counters reflect real work: every live file was actually reparsed.
        self.files_reparsed += stats["files"]
        return {"migrated": True, "to": EXTRACTION_VERSION,
                "from": cur_ver, "backup": str(backup),
                "files_reextracted": stats["files"],
                "scopes": stats["scopes"],
                "parse_error_count": len(stats["parse_errors"]),
                "parse_cache_cleared": True,
                "heads_preserved": True,
                "incomplete": bool(stats["grammar_unavailable"]),
                "grammar_unavailable": {
                    k: len(v) for k, v in stats["grammar_unavailable"].items()}}

    # ---------------- extraction backup / snapshot helpers ----------------
    @staticmethod
    def _fsync_path(path: Path) -> None:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    @staticmethod
    def _file_sha256(path: Path) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()

    def _snapshot(self, db, dest: Path) -> Path:
        """Consistent single-file copy of the live DB INCLUDING committed WAL
        frames (SQLite online-backup API reads through the connection, so a
        checkpoint that could not complete never loses data).  Written to a
        temp file, converted to a self-contained rollback-journal file and
        fsynced before being moved into place."""
        tmp = dest.with_name(dest.name + ".tmp")
        for p in (tmp, dest):
            p.unlink(missing_ok=True)
        out = sqlite3.connect(str(tmp), isolation_level=None)
        try:
            db.backup(out)
            out.execute("PRAGMA journal_mode=DELETE")
        finally:
            out.close()
        self._fsync_path(tmp)
        os.replace(tmp, dest)
        return dest

    def _restore_snapshot(self, snap: Path) -> None:
        """Replace the live DB with ``snap`` (atomic rename of an fsynced
        copy).  Stale -wal/-shm are removed first so they can never be
        replayed onto the restored file."""
        db = getattr(self._local, "db", None)
        if db is not None:
            db.close()
        self._local.db = None
        for suffix in ("-wal", "-shm"):
            self.path.with_name(self.path.name + suffix).unlink(
                missing_ok=True)
        tmp = self.path.with_name(self.path.name + ".restore-tmp")
        shutil.copyfile(snap, tmp)
        self._fsync_path(tmp)
        os.replace(tmp, self.path)
        snap.unlink(missing_ok=True)

    def _original_extraction_backup(self, db) -> Path:
        """Return the verified ORIGINAL pre-migration backup for the current
        extraction-migration cycle, creating it only when the live DB is
        provably still the original (no partial v3 rows committed).

        Cycle binding: a random id is committed into the live DB's
        ``schema_meta`` BEFORE the snapshot, so the backup carries the same
        id; a sidecar ``.sha256`` (written before the backup is linked into
        place) pins its bytes.  A retry reuses the backup only after
        verifying id, sidecar hash, SQLite integrity and pre-v3 extraction
        version; anything else fails closed with the database untouched.
        An existing backup is NEVER overwritten (no-clobber ``os.link``); a
        backup left by a different, completed cycle is preserved and this
        cycle's backup gets a distinct id-suffixed name.
        """
        meta = dict(db.execute(
            "SELECT key, value FROM schema_meta WHERE key IN (?, ?)",
            (_XBACKUP_ID, _XPARTIAL)).fetchall())
        cycle = meta.get(_XBACKUP_ID)
        partial = meta.get(_XPARTIAL) == "1"
        base = self.path.with_name(
            f"{self.path.name}.extraction-v{EXTRACTION_VERSION}-backup")

        def fail(msg: str):
            raise RuntimeError(
                f"structural extraction migration to v{EXTRACTION_VERSION} "
                f"refused (database left untouched): {msg}")

        if cycle is not None:
            for cand in (base, base.with_name(f"{base.name}.{cycle}")):
                if cand.exists() and self._backup_cycle(cand) == cycle:
                    self._verify_backup(cand, cycle, fail)
                    return cand
            if partial:
                fail(f"the original pre-v{EXTRACTION_VERSION} backup for "
                     f"migration cycle {cycle} is missing or replaced and "
                     f"the live database is already partially migrated; "
                     f"restore the original backup (or move it back to "
                     f"{base}) before retrying")
        elif partial:
            fail("the live database is partially migrated but carries no "
                 "backup cycle id; refusing to treat it as the original")
        # Live DB is still the untouched original: start (or restart) the
        # cycle.  Commit the id first so it is inside the snapshot.
        if cycle is None:
            cycle = os.urandom(8).hex()
            db.execute("INSERT OR REPLACE INTO schema_meta VALUES(?, ?)",
                       (_XBACKUP_ID, cycle))
        dest = base if not base.exists() else \
            base.with_name(f"{base.name}.{cycle}")
        side = dest.with_name(dest.name + ".sha256")
        stage = self._snapshot(db, dest.with_name(dest.name + ".staging"))
        digest = self._file_sha256(stage)
        side_tmp = side.with_name(side.name + ".tmp")
        side_tmp.write_text(digest + "\n")
        self._fsync_path(side_tmp)
        os.replace(side_tmp, side)
        try:
            os.link(stage, dest)           # no-clobber: never overwrite
        except FileExistsError:
            stage.unlink(missing_ok=True)
            fail(f"backup {dest} appeared concurrently; not overwriting it")
        stage.unlink(missing_ok=True)
        return dest

    @staticmethod
    def _backup_cycle(path: Path):
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro&immutable=1",
                                  uri=True)
            try:
                row = con.execute("SELECT value FROM schema_meta WHERE "
                                  "key=?", (_XBACKUP_ID,)).fetchone()
            finally:
                con.close()
        except sqlite3.DatabaseError:
            return None
        return row[0] if row else None

    def _verify_backup(self, path: Path, cycle: str, fail) -> None:
        side = path.with_name(path.name + ".sha256")
        try:
            want = side.read_text().strip()
        except OSError:
            fail(f"backup {path} has no integrity sidecar {side}")
        if self._file_sha256(path) != want:
            fail(f"backup {path} does not match its recorded sha256 "
                 f"(corrupted or modified); refusing to use or replace it")
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro&immutable=1",
                                  uri=True)
            try:
                ok = con.execute("PRAGMA integrity_check").fetchone()[0]
                rows = dict(con.execute(
                    "SELECT key, value FROM schema_meta").fetchall())
            finally:
                con.close()
        except sqlite3.DatabaseError as exc:
            fail(f"backup {path} is not a readable SQLite database: {exc}")
        if ok != "ok":
            fail(f"backup {path} failed SQLite integrity_check: {ok}")
        ver = rows.get("extraction")
        if rows.get(_XBACKUP_ID) != cycle or rows.get(_XPARTIAL) == "1" or (
                ver is not None and str(ver).isdigit()
                and int(ver) >= EXTRACTION_VERSION):
            fail(f"backup {path} is not the original pre-"
                 f"v{EXTRACTION_VERSION} snapshot of this migration cycle")

    # ---------------- capabilities ----------------
    @staticmethod
    def capabilities() -> dict:
        ts_ok = not isinstance(_TS_ENGINE, Exception)
        ts = "tree_sitter" if ts_ok else "unavailable"
        lx = _LX.capabilities()
        return {
            "python": "ast",
            "typescript": ts, "tsx": ts, "javascript": ts,
            "csharp": lx["csharp"], "swift": lx["swift"], "rust": lx["rust"],
            "tree_sitter_error": None if ts_ok else str(_TS_ENGINE),
            "grammar_errors": lx["grammar_errors"],
            "extraction_version": EXTRACTION_VERSION,
        }

    @staticmethod
    def language_of(path: str) -> str:
        suffix = Path(path).suffix.lower()
        if suffix in PY_EXTENSIONS:
            return "python"
        return {".ts": "typescript", ".tsx": "tsx", ".js": "javascript",
                ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
                ".swift": "swift", ".cs": "csharp", ".rs": "rust"}.get(
                    suffix, "text")

    # ---------------- parsing (whole file only, with incremental cache) ----
    def parse_file(self, path: str, text: str):
        """Parse ONE WHOLE file as one program (never a fragment).

        A file above ``MAX_FILE_PARSE_BYTES`` is refused with an explicit
        ``parse_error`` and produces no symbols/edges; the refusal is never
        cached (the policy may be raised later) and never silently
        truncated.
        """
        language = self.language_of(path)
        sha = sha256_text(text)
        db = self._conn()
        refusal = file_parse_refusal(len(text.encode("utf-8", "replace")))
        if refusal is not None:
            self.parse_cache_misses += 1
            self.oversized_refused += 1
            return [], [], {"parse_error": refusal}, language, sha
        row = db.execute(
            "SELECT payload FROM parse_cache WHERE language=? AND source_hash=? AND path=?",
            (language, sha, path)).fetchone()
        if row is not None:
            self.parse_cache_hits += 1
            payload = json.loads(row[0])
            return ([tuple(s) for s in payload["symbols"]],
                    [tuple(e) for e in payload["edges"]],
                    payload.get("errors", {}), language, sha)
        self.parse_cache_misses += 1
        cacheable = True
        if language == "python":
            symbols, edges, errors = extract_python(path, text)
        elif language in ("typescript", "tsx", "javascript"):
            symbols, edges, errors = extract_typescript(path, text, language)
        elif language in GRAMMAR_LANGUAGES:
            symbols, edges, errors, cacheable = _LX.extract(
                path, text, language)
        else:
            symbols, edges, errors = [], [], {}
        if not cacheable:
            # Grammar unavailable: explicit error, never cached so a fixed
            # environment re-parses instead of replaying an empty payload.
            return symbols, edges, errors, language, sha
        with self._write_lock:
            db.execute(
                "INSERT OR REPLACE INTO parse_cache VALUES(?,?,?,?,?)",
                (language, sha, path,
                 json.dumps({"symbols": symbols, "edges": edges, "errors": errors}),
                 time.time()))
        return symbols, edges, errors, language, sha

    # ---------------- publication ----------------
    # ---- scope authority ----
    @staticmethod
    def _scope_owner(meta: dict | None) -> str | None:
        v = (meta or {}).get("source_instance")
        if v is None:
            return None
        v = str(v).strip()
        return v or None

    def _check_scope(self, db, project, worktree, meta) -> None:
        """source_instance is authoritative for a (project, worktree) scope.

        Once a head carries a bound owner, a publication must claim THAT
        owner.  A missing, empty or different claimed identity is refused -
        an owner-less publication can never ERASE the bound authority, and a
        second machine's snapshot can never interleave with the owner's.
        A scope that has never been bound (legacy compatibility) stays open.
        """
        claimed = self._scope_owner(meta)
        row = db.execute(
            "SELECT meta FROM heads WHERE project=? AND worktree=? AND "
            "head='structural'", (project, worktree)).fetchone()
        if row is None:
            return
        try:
            owner = self._scope_owner(json.loads(row["meta"]))
        except (ValueError, TypeError):
            owner = None
        if not owner:
            return
        if not claimed:
            raise ScopeConflict(
                f"scope {project}/{worktree} is owned by source_instance "
                f"{owner!r}; refusing publication with missing/empty "
                f"source_instance (owner authority cannot be erased)")
        if owner != claimed:
            raise ScopeConflict(
                f"scope {project}/{worktree} is owned by source_instance "
                f"{owner!r}; refusing publication from {claimed!r}")

    def publish(self, project: str, worktree: str, generation: str,
                files: dict[str, str], seq: int | None = None,
                meta: dict | None = None) -> dict:
        """Parse + publish the structural snapshot INCREMENTALLY.

        The caller still passes the FULL manifest (server-side ingest is
        full-manifest today).  The delta is computed here against the
        persisted per-file hashes of the live scope:

        * a file whose sha256 is unchanged is neither re-read into the parser
          nor rewritten to the database - its existing rows keep serving;
        * only changed/new files are parsed and have their rows replaced;
        * files absent from the manifest have their rows deleted.

        The head still advances monotonically on every accepted publication
        (including a pure no-op), so freshness never regresses.  Raises
        Superseded if `seq` is older than the current structural head, and
        ScopeConflict if another source instance owns the scope.
        """
        if seq is None:
            seq = next_seq()
        db = self._conn()
        incoming = {p: sha256_text(t) for p, t in files.items()}

        # Delta computation with STALE-BASE REVALIDATION.  The diff is
        # captured in a pinned read and the changed files are parsed OUTSIDE
        # the write lock (potentially slowly), so by the time this publisher
        # reaches the write transaction another publication may have
        # rewritten the base rows.  The seq guard alone cannot catch this: a
        # NEWER seq whose diff was computed against an OLDER base would
        # "keep" rows that no longer match any real manifest (the parent
        # reproduced exactly that lost-file-change race).  Therefore the
        # persisted hashes are re-read inside the write transaction and
        # compared to the base the delta was computed against; on any change
        # the delta is recomputed from the new base (bounded, so a live
        # writer is never retried forever).  The publication is only accepted
        # when its diff is provably against the rows being replaced.
        for _attempt in range(4):
            # Snapshot the accepted hashes to diff against (pinned read).
            # The supersession decision is NOT made here: the single
            # authoritative guard lives inside the write transaction below,
            # so this method has exactly one place that can accept or reject
            # a publication.
            with self.pinned() as rdb:
                self._check_scope(rdb, project, worktree, meta)
                persisted = {r["path"]: r["sha256"] for r in rdb.execute(
                    "SELECT path, sha256 FROM files WHERE project=? AND "
                    "worktree=?", (project, worktree)).fetchall()}

            changed = sorted(p for p, sha in incoming.items()
                             if persisted.get(p) != sha)
            deleted = sorted(set(persisted) - set(incoming))
            unchanged = len(incoming) - len(changed)

            # Parse ONLY the changed/new files. Unchanged files are not even
            # read by the parser, so parse_cache counters stay honest: no
            # work happens.
            parsed = []
            errors: dict[str, str] = {}
            for path in changed:
                symbols, edges, err, language, sha = self.parse_file(
                    path, files[path])
                if err.get("parse_error"):
                    errors[path] = err["parse_error"]
                parsed.append((path, files[path], sha, language,
                               symbols, edges))

            with self._write_lock:
                db.execute("BEGIN IMMEDIATE")
                try:
                    # Re-check under the write lock: another publisher may
                    # have advanced the head (or claimed the scope) since
                    # the diff.
                    self._check_scope(db, project, worktree, meta)
                    cur = db.execute(
                        "SELECT generation, seq FROM heads WHERE project=? "
                        "AND worktree=? AND head='structural'",
                        (project, worktree)).fetchone()
                    if cur is not None and int(cur["seq"]) >= int(seq):
                        db.execute("ROLLBACK")
                        raise Superseded(
                            f"structural head is seq={cur['seq']} "
                            f"(generation {cur['generation']}); refusing "
                            f"obsolete publish seq={seq} "
                            f"generation={generation}")
                    # STALE-BASE REVALIDATION: the rows this delta was
                    # computed against must still be the live rows.  If
                    # another publication replaced the base since the
                    # pinned read, this delta's "unchanged" set is unproven
                    # - retry against the new base instead of committing a
                    # mix of two publishers' observations.
                    now_persisted = {
                        r["path"]: r["sha256"] for r in db.execute(
                            "SELECT path, sha256 FROM files WHERE project=? "
                            "AND worktree=?",
                            (project, worktree)).fetchall()}
                    if now_persisted != persisted:
                        db.execute("ROLLBACK")
                        continue          # recompute the delta, re-parse
                    for path in changed + deleted:
                        for table in ("files", "symbols", "edges"):
                            db.execute(
                                f"DELETE FROM {table} WHERE project=? AND "
                                f"worktree=? AND path=?",
                                (project, worktree, path))
                    for path, text, sha, language, symbols, edges in parsed:
                        db.execute("INSERT INTO files VALUES(?,?,?,?,?,?,?)",
                                   (project, worktree, generation, path,
                                    sha, language, text))
                        for ident, name, kind, scope, line, col, eline, \
                                ecol in symbols:
                            db.execute(
                                "INSERT OR REPLACE INTO symbols "
                                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (project, worktree, generation, ident,
                                 path, name, kind, scope, language, line,
                                 col, eline, ecol, sha))
                        for owner, kind, target, alias, resolution, \
                                line, col, detail in edges:
                            db.execute(
                                "INSERT INTO edges "
                                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (project, worktree, generation, path,
                                 owner, kind, target, alias, resolution,
                                 line, col, detail or "", sha))
                    # The head ALWAYS advances, even for a no-op delta: the
                    # source is proven current at this seq/generation.
                    db.execute(
                        "INSERT OR REPLACE INTO heads VALUES(?,?,?,?,?,?,?)",
                        (project, worktree, "structural", generation,
                         int(seq), time.time(), json.dumps(meta or {})))
                    db.execute("COMMIT")
                except (Superseded, ScopeConflict):
                    raise
                except Exception:
                    db.execute("ROLLBACK")
                    raise
                break                     # committed on a proven base
        else:
            raise RuntimeError(
                f"structural publish for {project}/{worktree} could not "
                f"stabilize a diff base after 4 attempts (concurrent "
                f"publications keep changing it); retry the publication")

        self.files_unchanged += unchanged
        self.files_reparsed += len(changed)
        self.files_deleted += len(deleted)
        if not changed and not deleted:
            self.noop_publishes += 1

        with self.pinned() as rdb:
            totals = rdb.execute(
                "SELECT (SELECT COUNT(*) FROM symbols WHERE project=? AND worktree=?) s,"
                " (SELECT COUNT(*) FROM edges WHERE project=? AND worktree=?) e",
                (project, worktree, project, worktree)).fetchone()
        return {"generation": generation, "seq": int(seq), "head": "structural",
                "files": len(incoming),
                "symbols": int(totals["s"]),
                "edges": int(totals["e"]),
                "parse_errors": errors,
                "delta": {"changed": len(changed), "deleted": len(deleted),
                          "unchanged": unchanged,
                          "no_op": not changed and not deleted,
                          "changed_paths": changed[:50],
                          "deleted_paths": deleted[:50]},
                "parse_cache": {"hits": self.parse_cache_hits,
                                "misses": self.parse_cache_misses},
                "capabilities": self.capabilities()}

    def publish_sliced(self, project: str, worktree: str, generation: str,
                       files: dict[str, str], seq: int | None = None,
                       meta: dict | None = None, slice_files: int = 500,
                       slice_bytes: int = 2 * 1024 * 1024,
                       admit=None):
        """Delta publish with BOUNDED AST work and admission between groups.

        Differs from ``publish`` ONLY in how whole-file parses are grouped
        and admitted, never in what is parsed:

        * the changed-file list is packed into GROUPS OF WHOLE FILES of at
          most ``slice_files`` files / ``slice_bytes`` bytes; every file in
          a group is parsed exactly once, as one complete program, with the
          same whole-file parser (and parse cache) ``publish`` uses, so
          syntax, scope, absolute coordinates, identities, hashes and
          provenance are identical to a whole publish;
        * a file larger than ``slice_bytes`` is NOT split: it forms an
          EXCLUSIVE indivisible group parsed under the whole-capacity
          admission slot (``admit(float('inf'))``);
        * a file larger than ``MAX_FILE_PARSE_BYTES`` is REFUSED by the
          parser's explicit max-file-size policy (per-file ``parse_error``,
          content row still mirrored, no symbol/edge rows, no admission
          taken) — reported in ``oversized`` metrics, never silently
          truncated or parsed as fragments;
        * before each group the caller's ``admit(cost)`` context manager is
          entered, so the publisher yields between groups: the global hard
          capacity is charged ONLY while real parse work runs and is fully
          released between groups (no uncharged execution);
        * the write transaction still commits the COMPLETE current
          generation (all groups, all changed+deleted files) ATOMICALLY with
          the stale-base revalidation, so no row/head mixed state is ever
          visible.

        Raises Superseded / ScopeConflict / RuntimeError(exhausted retries)
        exactly like ``publish``.  If ``admit`` denies forever, this method
        returns ``None`` — the generation was NOT published; the caller must
        retry it (bounded latest-pending reconciliation, never a drop).
        """
        def _nbytes(text: str) -> int:
            return len(text.encode("utf-8", "replace"))

        def _group_plan(order, texts):
            """Groups of WHOLE files.  Returns [(paths, kind)] with kind in
            {"normal", "exclusive", "refused"}."""
            cur, cur_bytes, out = [], 0, []
            for p in order:
                b = _nbytes(texts[p])
                if file_parse_refusal(b) is not None or b > max(1, slice_bytes):
                    # Policy refusal (no parse, no admission) or an
                    # over-budget file: an indivisible single-file group.
                    if cur:
                        out.append((cur, "normal"))
                        cur, cur_bytes = [], 0
                    out.append(([p], "refused" if file_parse_refusal(b)
                                is not None else "exclusive"))
                    continue
                if cur and (len(cur) >= max(1, slice_files) or
                            cur_bytes + b > max(1, slice_bytes)):
                    out.append((cur, "normal"))
                    cur, cur_bytes = [], 0
                cur.append(p)
                cur_bytes += b
            if cur:
                out.append((cur, "normal"))
            return out

        def _parse_group(paths, texts, errors):
            parsed = []
            for path in paths:
                # Whole-file parse, identical to publish(): one program,
                # absolute coordinates, shared parse cache.
                syms, eds, err, language, sha = self.parse_file(
                    path, texts[path])
                if err.get("parse_error"):
                    errors[path] = err["parse_error"]
                parsed.append((path, texts[path], sha, language, syms, eds))
            return parsed

        if seq is None:
            seq = next_seq()
        db = self._conn()
        incoming = {p: sha256_text(t) for p, t in files.items()}
        oversized = {"slice_bytes": max(1, int(slice_bytes)),
                     "max_file_parse_bytes": int(MAX_FILE_PARSE_BYTES),
                     "files_parsed_exclusive": 0, "bytes_parsed_exclusive": 0,
                     "files_refused": 0, "bytes_refused": 0,
                     "refused_paths": [], "whole_file_parses": 0,
                     "groups": 0}
        for _attempt in range(4):
            with self.pinned() as rdb:
                self._check_scope(rdb, project, worktree, meta)
                persisted = {r["path"]: r["sha256"] for r in rdb.execute(
                    "SELECT path, sha256 FROM files WHERE project=? AND "
                    "worktree=?", (project, worktree)).fetchall()}
            changed = sorted(p for p, sha in incoming.items()
                             if persisted.get(p) != sha)
            deleted = sorted(set(persisted) - set(incoming))
            unchanged = len(incoming) - len(changed)
            errors: dict[str, str] = {}
            all_parsed: list = []
            denied = None
            for k in ("files_parsed_exclusive", "bytes_parsed_exclusive",
                      "files_refused", "bytes_refused", "whole_file_parses",
                      "groups"):
                oversized[k] = 0
            oversized["refused_paths"] = []
            for group, gkind in _group_plan(changed, files):
                gbytes = sum(_nbytes(files[p]) for p in group)
                exclusive = gkind == "exclusive"
                refused = gkind == "refused"
                oversized["groups"] += 1
                if refused:
                    # Policy refusal: the parser records the explicit
                    # error; no admission is taken because no parse work
                    # happens.  Counted honestly, never silently dropped.
                    parsed = _parse_group(group, files, errors)
                    oversized["files_refused"] += 1
                    oversized["bytes_refused"] += gbytes
                    oversized["refused_paths"].append(group[0])
                elif admit is not None:
                    slot = admit(float("inf") if exclusive else 1.0)
                    if not getattr(slot, "admitted", True):
                        # REAL denial: no parse happens, no charge is kept,
                        # the caller retries the whole generation.
                        denied = getattr(slot, "reason", "admission denied")
                        break
                    with slot:
                        parsed = _parse_group(group, files, errors)
                else:
                    parsed = _parse_group(group, files, errors)
                if exclusive:
                    oversized["files_parsed_exclusive"] += 1
                    oversized["bytes_parsed_exclusive"] += gbytes
                    self.oversized_exclusive_parses += 1
                if not refused:
                    oversized["whole_file_parses"] += len(group)
                all_parsed += parsed
            if denied is not None:
                return None
            with self._write_lock:
                db.execute("BEGIN IMMEDIATE")
                try:
                    self._check_scope(db, project, worktree, meta)
                    cur = db.execute(
                        "SELECT generation, seq FROM heads WHERE project=? "
                        "AND worktree=? AND head='structural'",
                        (project, worktree)).fetchone()
                    if cur is not None and int(cur["seq"]) >= int(seq):
                        db.execute("ROLLBACK")
                        raise Superseded(
                            f"structural head is seq={cur['seq']} "
                            f"(generation {cur['generation']}); refusing "
                            f"obsolete publish seq={seq} "
                            f"generation={generation}")
                    now_persisted = {
                        r["path"]: r["sha256"] for r in db.execute(
                            "SELECT path, sha256 FROM files WHERE project=? "
                            "AND worktree=?",
                            (project, worktree)).fetchall()}
                    if now_persisted != persisted:
                        db.execute("ROLLBACK")
                        continue
                    for path in changed + deleted:
                        for table in ("files", "symbols", "edges"):
                            db.execute(
                                f"DELETE FROM {table} WHERE project=? AND "
                                "worktree=? AND path=?",
                                (project, worktree, path))
                    for path, text, sha, language, symbols, edges \
                            in all_parsed:
                        db.execute("INSERT INTO files VALUES(?,?,?,?,?,?,?)",
                                   (project, worktree, generation, path,
                                    sha, language, text))
                        for ident, name, kind, scope, line, col, eline, \
                                ecol in symbols:
                            db.execute(
                                "INSERT OR REPLACE INTO symbols "
                                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (project, worktree, generation, ident,
                                 path, name, kind, scope, language, line,
                                 col, eline, ecol, sha))
                        for owner, kind, target, alias, resolution, \
                                line, col, detail in edges:
                            db.execute(
                                "INSERT INTO edges "
                                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (project, worktree, generation, path,
                                 owner, kind, target, alias, resolution,
                                 line, col, detail or "", sha))
                    db.execute(
                        "INSERT OR REPLACE INTO heads VALUES(?,?,?,?,?,?,?)",
                        (project, worktree, "structural", generation,
                         int(seq), time.time(), json.dumps(meta or {})))
                    db.execute("COMMIT")
                except (Superseded, ScopeConflict):
                    raise
                except Exception:
                    db.execute("ROLLBACK")
                    raise
                break
        else:
            raise RuntimeError(
                f"structural publish for {project}/{worktree} could not "
                f"stabilize a diff base after 4 attempts (concurrent "
                f"publications keep changing it); retry the publication")

        self.files_unchanged += unchanged
        self.files_reparsed += len(changed)
        self.files_deleted += len(deleted)
        if not changed and not deleted:
            self.noop_publishes += 1

        with self.pinned() as rdb:
            totals = rdb.execute(
                "SELECT (SELECT COUNT(*) FROM symbols WHERE project=? AND worktree=?) s,"
                " (SELECT COUNT(*) FROM edges WHERE project=? AND worktree=?) e",
                (project, worktree, project, worktree)).fetchone()
        return {"generation": generation, "seq": int(seq), "head": "structural",
                "files": len(incoming),
                "symbols": int(totals["s"]),
                "edges": int(totals["e"]),
                "parse_errors": errors,
                "delta": {"changed": len(changed), "deleted": len(deleted),
                          "unchanged": unchanged,
                          "no_op": not changed and not deleted,
                          "changed_paths": changed[:50],
                          "deleted_paths": deleted[:50]},
                "parse_cache": {"hits": self.parse_cache_hits,
                                "misses": self.parse_cache_misses},
                "oversized": dict(oversized,
                                  refused_paths=oversized["refused_paths"][:50]),
                "capabilities": self.capabilities()}

    def publish_semantic(self, project: str, worktree: str, generation: str,
                         seq: int, meta: dict | None = None) -> dict:
        """Record the semantic (embedding) freshness head, independently."""
        db = self._conn()
        with self._write_lock:
            db.execute("BEGIN IMMEDIATE")
            try:
                cur = db.execute(
                    "SELECT generation, seq FROM heads WHERE project=? AND worktree=? AND head='semantic'",
                    (project, worktree)).fetchone()
                if cur is not None and int(cur["seq"]) >= int(seq):
                    db.execute("ROLLBACK")
                    raise Superseded(
                        f"semantic head is seq={cur['seq']} (generation "
                        f"{cur['generation']}); refusing obsolete publish seq={seq}")
                db.execute("INSERT OR REPLACE INTO heads VALUES(?,?,?,?,?,?,?)",
                           (project, worktree, "semantic", generation, int(seq),
                            time.time(), json.dumps(meta or {})))
                db.execute("COMMIT")
            except Superseded:
                raise
            except Exception:
                db.execute("ROLLBACK")
                raise
        return {"head": "semantic", "generation": generation, "seq": int(seq)}

    # ---------------- reads ----------------
    def head(self, project, worktree, head="structural"):
        with self.pinned() as db:
            row = db.execute(
                "SELECT generation, seq, published, meta FROM heads WHERE "
                "project=? AND worktree=? AND head=?",
                (project, worktree, head)).fetchone()
        if row is None:
            return None
        return {"generation": row["generation"], "seq": int(row["seq"]),
                "published": row["published"], "meta": json.loads(row["meta"])}

    def source_instance(self, project, worktree):
        """Authoritative source instance currently owning this scope."""
        h = self.head(project, worktree)
        return self._scope_owner(h["meta"]) if h else None

    def generation(self, project, worktree):
        h = self.head(project, worktree)
        return h["generation"] if h else None

    @staticmethod
    def _limit(n, cap=200):
        try:
            n = int(n)
        except (TypeError, ValueError):
            n = 20
        return max(1, min(n, cap))

    def search_symbols(self, project, worktree, query, limit=20, kind=None,
                       exact_only=True):
        h = self.head(project, worktree)
        if not h:
            return []
        gen = h["generation"]
        q = (query or "").strip()
        # A slash (or a recognised source extension) is a file query, not a
        # symbol whose name happens to be the path suffix.  In particular,
        # ``core/sim/movement.ts`` must never degrade into an ``ts`` lookup.
        # The app layer uses ``symbols_in_path``/``file_in_path`` to expose
        # path hits, but this method also fails closed for direct callers.
        if self.is_path_query(q):
            return self.symbols_in_path(project, worktree, q, limit=limit,
                                        kind=kind)
        # Preserve the owning scope for an exact qualified symbol lookup.
        # ``Alpha.shared`` is not interchangeable with every ``shared``.
        qualified_scope = None
        symbol_query = q.split("::")[-1]
        if "." in symbol_query:
            qualified_scope, term = symbol_query.rsplit(".", 1)
        else:
            term = symbol_query
        # Live-scope read: rows belong to (project, worktree); the row's own
        # `generation` column is provenance only and is NEVER a read filter,
        # so a file carried forward unchanged from an older generation stays
        # visible under the current head.
        sql = ("SELECT identity,name,kind,scope,path,language,line,col,end_line,"
               "end_col,source_hash,generation AS row_generation FROM symbols "
               "WHERE project=? AND worktree=? AND ")
        params = [project, worktree]
        if exact_only:
            sql += "name=? "
            params.append(term)
        else:
            sql += "(name=? OR name LIKE ?) "
            params += [term, f"%{term}%"]
        if kind:
            sql += "AND kind=? "
            params.append(kind)
        if qualified_scope and exact_only:
            sql += "AND scope=? "
            params.append(qualified_scope)
        sql += "ORDER BY (name=?) DESC, path, line LIMIT ?"
        params += [term, self._limit(limit)]
        with self.pinned() as db:
            rows = db.execute(sql, params).fetchall()
        return [dict(r, generation=gen, head_seq=h["seq"]) for r in rows]

    @staticmethod
    def is_path_query(query: str) -> bool:
        """Whether *query* is an exact relative source-path request.

        Keep this deliberately narrow: a slash is always path-shaped, while
        a bare filename is only path-shaped for an indexed source extension.
        This prevents both path suffix leakage and treating dotted symbols as
        files.
        """
        q = (query or "").strip()
        return "/" in q or Path(q).suffix.lower() in (
            PY_EXTENSIONS | TS_EXTENSIONS | GRAMMAR_EXTENSIONS)

    def symbols_in_path(self, project, worktree, path, limit=20, kind=None):
        """Return symbols only from an exact snapshot-relative path."""
        with self.pinned() as db:
            h = self.head(project, worktree)
            if not h:
                return []
            sql = ("SELECT identity,name,kind,scope,path,language,line,col,"
                   "end_line,end_col,source_hash,generation AS row_generation "
                   "FROM symbols WHERE project=? AND worktree=? AND path=? ")
            params = [project, worktree, path]
            if kind:
                sql += "AND kind=? "
                params.append(kind)
            sql += "ORDER BY line LIMIT ?"
            params.append(self._limit(limit))
            rows = db.execute(sql, params).fetchall()
        return [dict(r, generation=h["generation"], head_seq=h["seq"])
                for r in rows]

    def file_in_path(self, project, worktree, path):
        """Return exact file metadata, or None; never use a fuzzy path match."""
        with self.pinned() as db:
            h = self.head(project, worktree)
            if not h:
                return None
            row = db.execute(
                "SELECT path,sha256,language,generation AS row_generation FROM "
                "files WHERE project=? AND worktree=? AND path=?",
                (project, worktree, path)).fetchone()
        if row is None:
            return None
        return dict(row, generation=h["generation"], head_seq=h["seq"])

    def dependencies(self, project, worktree, path, limit=100, depth=1):
        """Import edges out of `path`, optionally following same-project files.

        Only depth 1 is authoritative. Deeper traversal resolves module names
        to paths heuristically (`a.b.c -> a/b/c.py`), because no proven path
        resolution (package roots, tsconfig paths) exists in the parser;
        depth>1 rows are labelled `heuristic_path` and the response says so,
        rather than claiming authoritative traversal.
        """
        with self.pinned() as db:
            h = self.head(project, worktree)
            if not h:
                return []
            gen = h["generation"]
            depth = max(1, min(int(depth), 3))
            seen, frontier, out = set(), [path], []
            known_files = {r["path"] for r in db.execute(
                "SELECT path FROM files WHERE project=? AND worktree=?",
                (project, worktree)).fetchall()}
            for level in range(depth):
                nxt = []
                for p in frontier:
                    if p in seen:
                        continue
                    seen.add(p)
                    rows = db.execute(
                        "SELECT path,edge_kind,target,alias,resolution,line,col,"
                        "detail,source_hash FROM edges WHERE project=? AND "
                        "worktree=? AND path=? AND edge_kind='import' "
                        "ORDER BY line LIMIT ?",
                        (project, worktree, p, self._limit(limit))).fetchall()
                    for r in rows:
                        row = dict(r, depth=level + 1, generation=gen,
                                   path_precision="exact" if level == 0
                                   else "heuristic")
                        out.append(row)
                        # Only follow a next hop when the guessed file EXISTS
                        # in this snapshot; otherwise keep the row but do not
                        # traverse into a fabricated path.
                        cand = r["target"].replace(".", "/") + ".py"
                        if cand in known_files:
                            nxt.append(cand)
                    if len(out) >= self._limit(limit):
                        return out[:self._limit(limit)]
                frontier = nxt
        return out[:self._limit(limit)]

    def references(self, project, worktree, target, limit=100, edge_kind=None,
                   resolution=None):
        with self.pinned() as db:
            h = self.head(project, worktree)
            if not h:
                return []
            gen = h["generation"]
            sql = ("SELECT path,source_identity,edge_kind,target,alias,"
                   "resolution,line,col,detail,source_hash FROM edges WHERE "
                   "project=? AND worktree=? AND target=? ")
            params = [project, worktree, target]
            if edge_kind:
                sql += "AND edge_kind=? "
                params.append(edge_kind)
            if resolution:
                sql += "AND resolution=? "
                params.append(resolution)
            sql += "ORDER BY path, line LIMIT ?"
            params.append(self._limit(limit))
            rows = db.execute(sql, params).fetchall()
        return [dict(r, generation=gen) for r in rows]

    def file_hashes(self, project, worktree) -> dict[str, str]:
        with self.pinned() as db:
            h = self.head(project, worktree)
            if not h:
                return {}
            rows = db.execute(
                "SELECT path, sha256 FROM files WHERE project=? AND worktree=?",
                (project, worktree)).fetchall()
        return {r["path"]: r["sha256"] for r in rows}

    def source(self, project, worktree, path, start_line=1, end_line=None):
        with self.pinned() as db:
            h = self.head(project, worktree)
            if not h:
                raise KeyError("no structural snapshot published")
            row = db.execute(
                "SELECT content, sha256, language FROM files WHERE project=? "
                "AND worktree=? AND path=?",
                (project, worktree, path)).fetchone()
        if row is None:
            raise KeyError(path)
        lines = row["content"].split("\n")
        s = max(1, int(start_line))
        e = len(lines) if end_line is None else min(len(lines), int(end_line))
        return {"path": path, "generation": h["generation"], "sha256": row["sha256"],
                "language": row["language"], "total_lines": len(lines),
                "start_line": s, "end_line": e,
                "content": "\n".join(lines[s - 1:e])}

    def status(self, project, worktree) -> dict:
        with self.pinned() as db:
            structural = self.head(project, worktree, "structural")
            semantic = self.head(project, worktree, "semantic")
            counts = {}
            if structural:
                row = db.execute(
                    "SELECT (SELECT COUNT(*) FROM files WHERE project=? AND worktree=?) f,"
                    " (SELECT COUNT(*) FROM symbols WHERE project=? AND worktree=?) s,"
                    " (SELECT COUNT(*) FROM edges WHERE project=? AND worktree=?) e",
                    (project, worktree) * 3).fetchone()
                counts = {"files": row["f"], "symbols": row["s"],
                          "edges": row["e"]}
        return {"structural": structural, "semantic": semantic,
                "counts": counts,
                "source_instance": self._scope_owner(
                    structural["meta"]) if structural else None,
                "schema_version": SCHEMA_VERSION,
                "extraction_version": EXTRACTION_VERSION,
                "extraction_migration": getattr(
                    self, "extraction_migration", None),
                "migration": self.migration,
                "delta": {"files_unchanged": self.files_unchanged,
                          "files_reparsed": self.files_reparsed,
                          "files_deleted": self.files_deleted,
                          "no_op_publishes": self.noop_publishes},
                "semantic_matches_structural": bool(
                    structural and semantic
                    and structural["generation"] == semantic["generation"]),
                "capabilities": self.capabilities(),
                "parse_cache": {"hits": self.parse_cache_hits,
                                "misses": self.parse_cache_misses}}

    def close(self):
        db = getattr(self._local, "db", None)
        if db is not None:
            db.close()
            self._local.db = None
