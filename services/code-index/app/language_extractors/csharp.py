"""C# structural extraction over the real tree-sitter-c-sharp grammar.

Extracted: namespaces (block and file-scoped), class/struct/interface/
enum/record/delegate, methods (each overload its own identity), local
functions are NOT extracted (they are body detail), constructors,
destructors, operators, properties, indexers (name ``this``), fields,
events, enum members; ``using`` directives (plain / static / alias /
global) as import edges; base lists as ``inherits`` edges; extension
methods as ``extends`` edges to the receiver type text; invocations and
object creations as ``call`` edges.

Scopes are dotted: namespace ``Outer.Inner`` -> class scope
``Outer.Inner`` -> member scope ``Outer.Inner.Foo``.  ``partial`` parts in
different files therefore share the scope while keeping distinct
occurrence identities.

Preprocessor: ``#if/#elif/#else`` branches are ALL walked (the grammar
keeps every branch); no define set is evaluated, so a symbol inside an
inactive branch is still listed.  This is a documented limitation.

Resolution: no semantic model (Roslyn) is used, so no call is ``exact``.
A bare call whose name is declared as a method/type in the same file is
``candidate`` (overloads / inheritance unresolved); a member call is
``candidate`` with the receiver text in ``detail``; anything else is
``unresolved``.  ``using`` targets are the literal namespace text
(``exact`` as an import statement, like Python absolute imports - the
namespace's existence is not verified).
"""
from __future__ import annotations

from ._common import (CANDIDATE, EXACT, MODULE, UNRESOLVED, Ctx, qualify,
                      walk_calls)

_TYPES = {
    "class_declaration": "class",
    "struct_declaration": "struct",
    "interface_declaration": "interface",
    "enum_declaration": "enum",
    "record_declaration": "record",
    "record_struct_declaration": "record",
}
_FUNCS = {
    "method_declaration": "method",
    "constructor_declaration": "constructor",
    "destructor_declaration": "destructor",
    "operator_declaration": "operator",
    "conversion_operator_declaration": "operator",
}
_CONTAINERS = {"declaration_list", "preproc_if", "preproc_elif",
               "preproc_else", "preproc_region", "enum_member_declaration_list"}


def _simple_name(ctx: Ctx, node) -> str:
    """Identifier text of a (possibly generic / qualified) type/name."""
    if node is None:
        return ""
    if node.type == "generic_name":
        for c in node.named_children:
            if c.type == "identifier":
                return ctx.src(c)
    if node.type == "qualified_name":
        return _simple_name(ctx, node.child_by_field_name("name"))
    if node.type == "alias_qualified_name":
        return _simple_name(ctx, node.child_by_field_name("name"))
    return ctx.src(node)


def extract(path: str, text: str, parser):
    ctx = Ctx(path, text, parser)
    declared: set[str] = set()       # method/type names declared in file

    def pre(node):
        if node.type in _TYPES or node.type in _FUNCS or \
                node.type == "local_function_statement":
            n = node.child_by_field_name("name")
            if n is not None:
                declared.add(ctx.src(n))
        return False
    walk_calls(ctx.root, pre)

    def using(node, owner):
        alias_node = node.child_by_field_name("name")
        rest = [c for c in node.named_children
                if alias_node is None or c != alias_node]
        target_node = rest[-1] if rest else None
        is_static = any(not c.is_named and c.type == "static"
                        for c in node.children)
        is_global = any(not c.is_named and c.type == "global"
                        for c in node.children)
        target = ctx.src(target_node)
        alias = ctx.src(alias_node) if alias_node is not None else None
        detail = " ".join(x for x in (
            "global" if is_global else "", "using static" if is_static else
            "using alias" if alias else "using") if x)
        ctx.add_edge(owner, "import", target, alias, EXACT, node, detail)

    def calls_in(body, owner):
        def visit(n):
            t = n.type
            if t in ("local_function_statement",) :
                # Its calls still belong to the enclosing member.
                return False
            if t == "invocation_expression":
                handle_invocation(n, owner)
            elif t == "object_creation_expression":
                ty = n.child_by_field_name("type")
                name = _simple_name(ctx, ty)
                ctx.add_edge(owner, "call", name, None,
                             CANDIDATE if name in declared else UNRESOLVED, n,
                             "object creation; constructor overload not "
                             "resolved" + ("" if name in declared else
                                           "; type not declared in this file"))
            return False
        walk_calls(body, visit)

    def handle_invocation(n, owner):
        fn = n.child_by_field_name("function")
        if fn is None:
            return
        if fn.type in ("identifier", "generic_name"):
            name = _simple_name(ctx, fn)
            if name in declared:
                ctx.add_edge(owner, "call", name, None, CANDIDATE, n,
                             "same-file declaration; overload/inheritance "
                             "not resolved")
            else:
                ctx.add_edge(owner, "call", name, None, UNRESOLVED, n,
                             "name not declared in this file")
        elif fn.type == "member_access_expression":
            name = _simple_name(ctx, fn.child_by_field_name("name"))
            recv = fn.child_by_field_name("expression")
            rtext = ctx.src(recv)[:120] if recv is not None else \
                ctx.src(fn)[:120]
            ctx.add_edge(owner, "call", name, None, CANDIDATE, n,
                         f"member call on receiver `{rtext}`; receiver type "
                         f"not inferred")
        elif fn.type == "conditional_access_expression":
            mb = [c for c in fn.named_children
                  if c.type == "member_binding_expression"]
            name = _simple_name(ctx, mb[0].named_children[-1]) if mb and \
                mb[0].named_children else ctx.src(fn)[:120]
            ctx.add_edge(owner, "call", name, None, CANDIDATE, n,
                         "null-conditional member call; receiver type not "
                         "inferred")
        else:
            ctx.add_edge(owner, "call", ctx.src(fn)[:120], None, UNRESOLVED,
                         n, "computed callee")

    def walk(node, scope: str, owner):
        """Declaration walk. ``scope`` is the dotted container scope."""
        # file-scoped namespace applies to the FOLLOWING siblings
        cur_scope = scope
        for child in node.named_children:
            t = child.type
            if t == "file_scoped_namespace_declaration":
                nm = ctx.src(child.child_by_field_name("name"))
                ctx.add_symbol(child, nm, "namespace", cur_scope)
                cur_scope = qualify(scope, nm)
                continue
            visit_decl(child, cur_scope, owner)

    def visit_decl(node, scope, owner):
        t = node.type
        if t == "using_directive":
            using(node, owner)
        elif t == "namespace_declaration":
            nm = ctx.src(node.child_by_field_name("name"))
            ctx.add_symbol(node, nm, "namespace", scope)
            body = node.child_by_field_name("body")
            if body is not None:
                walk(body, qualify(scope, nm), owner)
        elif t in _TYPES:
            nm_node = node.child_by_field_name("name")
            nm = ctx.src(nm_node)
            ident = ctx.add_symbol(node, nm, _TYPES[t], scope)
            for c in node.named_children:
                if c.type == "base_list":
                    for b in c.named_children:
                        if b.type == "argument_list":
                            continue
                        ctx.add_edge(ident, "inherits", _simple_name(ctx, b),
                                     None, CANDIDATE, b,
                                     "base type/interface (syntax; "
                                     "class vs interface not resolved)")
            inner = qualify(scope, nm)
            body = node.child_by_field_name("body")
            if body is not None:
                walk(body, inner, ident)
            # record primary-constructor parameters are not extracted as
            # properties (documented limitation).
        elif t == "delegate_declaration":
            nm = ctx.src(node.child_by_field_name("name"))
            ctx.add_symbol(node, nm, "delegate", scope)
        elif t in _FUNCS:
            if t == "operator_declaration":
                op = node.child_by_field_name("operator")
                nm = "operator " + (ctx.src(op) if op is not None else "?")
            elif t == "conversion_operator_declaration":
                nm = "operator " + ctx.src(node.child_by_field_name("type"))
            else:
                nm = ctx.src(node.child_by_field_name("name"))
            ident = ctx.add_symbol(node, nm, _FUNCS[t], scope)
            if t == "method_declaration":
                params = node.child_by_field_name("parameters")
                first = params.named_children[0] if params is not None and \
                    params.named_children else None
                if first is not None and first.type == "parameter" and any(
                        c.type == "modifier" and ctx.src(c) == "this"
                        for c in first.named_children):
                    ty = first.child_by_field_name("type")
                    ctx.add_edge(ident, "extends", ctx.src(ty), None,
                                 CANDIDATE, first,
                                 "extension method receiver type (syntax)")
            for field in ("body", "initializer"):
                b = node.child_by_field_name(field)
                if b is not None:
                    calls_in(b, ident)
            for c in node.named_children:
                if c.type in ("arrow_expression_clause",
                              "constructor_initializer"):
                    calls_in(c, ident)
        elif t in ("property_declaration", "indexer_declaration",
                   "event_declaration"):
            kind = {"property_declaration": "property",
                    "indexer_declaration": "indexer",
                    "event_declaration": "event"}[t]
            nm = "this" if t == "indexer_declaration" else \
                ctx.src(node.child_by_field_name("name"))
            ident = ctx.add_symbol(node, nm, kind, scope)
            for c in node.named_children:
                if c.type in ("accessor_list", "arrow_expression_clause",
                              "equals_value_clause"):
                    calls_in(c, ident)
            v = node.child_by_field_name("value")
            if v is not None and v.type not in ("arrow_expression_clause",):
                calls_in(v, ident)
        elif t in ("field_declaration", "event_field_declaration"):
            kind = "field" if t == "field_declaration" else "event"
            for vd in node.named_children:
                if vd.type != "variable_declaration":
                    continue
                for d in vd.named_children:
                    if d.type == "variable_declarator":
                        nm = ctx.src(d.child_by_field_name("name"))
                        ident = ctx.add_symbol(d, nm, kind, scope)
                        calls_in(d, ident)
        elif t == "enum_member_declaration":
            nm = ctx.src(node.child_by_field_name("name"))
            ctx.add_symbol(node, nm, "enum_member", scope)
        elif t in _CONTAINERS or t == "ERROR":
            # ERROR: error-recovered region; real declaration subtrees in it
            # are walked at the current scope (file still has parse_error).
            walk(node, scope, owner)
        elif t == "global_statement":
            calls_in(node, owner)
        else:
            # Unknown declaration-level node: only its calls are recorded.
            calls_in(node, owner)

    visit_decl = ctx.guarded(visit_decl)   # bounded declaration nesting
    walk(ctx.root, MODULE, None)
    return ctx.symbols, ctx.edges, ctx.errors()
