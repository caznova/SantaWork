"""Swift structural extraction over the real tree-sitter-swift grammar.

Extracted: protocol, class / struct / enum / actor (the grammar's
``class_declaration`` with ``declaration_kind``), ``extension`` (one symbol
PER extension block, named after the extended type, so repeated extensions
keep distinct occurrence identities), functions / methods (every overload
its own identity), ``init`` (constructor), ``deinit`` (destructor),
``subscript``, stored and computed properties, protocol requirements,
enum cases, typealias and associatedtype; ``import`` (incl. attributes
such as ``@testable`` and kind-qualified ``import struct M.T``) as import
edges; conformance / superclass lists as ``inherits`` edges; extensions as
``extends`` edges to the extended type; calls as ``call`` edges.

Scopes: members of a type or of an extension of that type share the scope
``<TypeName>`` (dotted for nesting), so ``View.draw`` finds the method in
the type body and in every extension, across files.

Resolution: no type checker / SourceKit index is used, so no call is
``exact``.  A bare call to a name declared (function or type) in the same
file is ``candidate``; a call to a name not declared in the file is
``unresolved`` (Swift resolves module-wide, which syntax cannot prove);
member calls are ``candidate`` with the receiver text in ``detail``.
"""
from __future__ import annotations

from ._common import (CANDIDATE, EXACT, MODULE, UNRESOLVED, Ctx, qualify,
                      walk_calls)

_DECL_KIND = {"class": "class", "struct": "struct", "enum": "enum",
              "actor": "actor", "extension": "extension"}
_BODIES = {"class_body", "enum_class_body", "protocol_body"}


def _type_name(ctx: Ctx, node) -> str:
    text = ctx.src(node)
    return text.split("<", 1)[0].strip()


def extract(path: str, text: str, parser):
    ctx = Ctx(path, text, parser)
    declared: set[str] = set()

    def pre(n):
        if n.type in ("function_declaration", "class_declaration",
                      "protocol_declaration", "typealias_declaration"):
            nm = n.child_by_field_name("name")
            if nm is not None:
                declared.add(_type_name(ctx, nm))
        return False
    walk_calls(ctx.root, pre)

    def handle_call(n, owner):
        callee = n.named_children[0] if n.named_children else None
        if callee is None:
            return
        if callee.type == "simple_identifier":
            name = ctx.src(callee)
            if name in declared:
                ctx.add_edge(owner, "call", name, None, CANDIDATE, n,
                             "same-file declaration; overload/labels not "
                             "resolved")
            else:
                ctx.add_edge(owner, "call", name, None, UNRESOLVED, n,
                             "name not declared in this file (module-wide "
                             "lookup not resolved)")
        elif callee.type == "navigation_expression":
            suffix = callee.child_by_field_name("suffix")
            sname = suffix.child_by_field_name("suffix") if suffix is not None \
                else None
            name = ctx.src(sname) if sname is not None else ctx.src(suffix)
            recv = callee.child_by_field_name("target")
            ctx.add_edge(owner, "call", name, None, CANDIDATE, n,
                         f"member call on receiver `{ctx.src(recv)[:120]}`; "
                         f"receiver type not inferred")
        else:
            ctx.add_edge(owner, "call", ctx.src(callee)[:120], None,
                         UNRESOLVED, n, "computed callee")

    def calls_in(node, owner):
        def visit(n):
            if n.type == "call_expression":
                handle_call(n, owner)
            return False
        walk_calls(node, visit)

    def property_names(node):
        out = []
        for i, c in enumerate(node.children):
            if node.field_name_for_child(i) != "name" or c.type != "pattern":
                continue
            b = c.child_by_field_name("bound_identifier")
            if b is not None:
                out.append(b)
            else:
                out += [s for s in c.named_children
                        if s.type == "simple_identifier"]
        return out

    def inheritance(node, ident):
        for c in node.named_children:
            if c.type == "inheritance_specifier":
                t = c.child_by_field_name("inherits_from") or c
                ctx.add_edge(ident, "inherits", _type_name(ctx, t), None,
                             CANDIDATE, t,
                             "superclass/protocol conformance (syntax; not "
                             "resolved)")

    def visit(node, scope, owner, in_type):
        t = node.type
        if t == "import_declaration":
            target_node = [c for c in node.named_children
                           if c.type == "identifier"]
            target = ctx.src(target_node[0]) if target_node else ""
            parts = []
            for c in node.named_children:
                if c.type == "modifiers":
                    parts.append(ctx.src(c))
            kw = [c.type for c in node.children if not c.is_named
                  and c.type not in ("import",)]
            detail = " ".join(parts + ["import"] + kw)
            ctx.add_edge(owner, "import", target, None, EXACT, node, detail)
        elif t == "protocol_declaration":
            nm = _type_name(ctx, node.child_by_field_name("name"))
            ident = ctx.add_symbol(node, nm, "protocol", scope)
            inheritance(node, ident)
            body = node.child_by_field_name("body")
            if body is not None:
                members(body, qualify(scope, nm), ident)
        elif t == "class_declaration":
            dk = node.child_by_field_name("declaration_kind")
            kind = _DECL_KIND.get(ctx.src(dk), "class") if dk is not None \
                else "class"
            nm = _type_name(ctx, node.child_by_field_name("name"))
            ident = ctx.add_symbol(node, nm, kind, scope)
            if kind == "extension":
                ctx.add_edge(ident, "extends", nm, None, CANDIDATE, node,
                             "extension of type (syntax; extended type not "
                             "resolved)")
            inheritance(node, ident)
            body = node.child_by_field_name("body")
            if body is not None:
                # Members of an extension share the extended type's scope.
                members(body, nm if kind == "extension" and scope == MODULE
                        else qualify(scope, nm), ident)
        elif t in ("function_declaration", "protocol_function_declaration"):
            nm = ctx.src(node.child_by_field_name("name"))
            kind = "method" if in_type else "function"
            ident = ctx.add_symbol(node, nm, kind, scope)
            body = node.child_by_field_name("body")
            if body is not None:
                calls_in(body, ident)
        elif t == "init_declaration":
            ident = ctx.add_symbol(node, "init", "constructor", scope)
            body = node.child_by_field_name("body")
            if body is not None:
                calls_in(body, ident)
        elif t == "deinit_declaration":
            ident = ctx.add_symbol(node, "deinit", "destructor", scope)
            body = node.child_by_field_name("body")
            if body is not None:
                calls_in(body, ident)
        elif t == "subscript_declaration":
            ident = ctx.add_symbol(node, "subscript", "subscript", scope)
            calls_in(node, ident)
        elif t in ("property_declaration", "protocol_property_declaration"):
            kind = "property" if in_type else "variable"
            idents = [ctx.add_symbol(n if len(property_names(node)) > 1
                                     else node, ctx.src(n), kind, scope)
                      for n in property_names(node)]
            if idents:
                calls_in(node, idents[0])
        elif t == "enum_entry":
            for i, c in enumerate(node.children):
                if node.field_name_for_child(i) == "name":
                    ctx.add_symbol(c, ctx.src(c), "enum_member", scope)
        elif t == "typealias_declaration":
            nm = ctx.src(node.child_by_field_name("name"))
            ctx.add_symbol(node, nm, "typealias", scope)
        elif t == "associatedtype_declaration":
            nm = ctx.src(node.child_by_field_name("name"))
            ctx.add_symbol(node, nm, "associatedtype", scope)
        elif t == "ERROR":
            # Error-recovered region: the grammar still produced real
            # declaration subtrees inside it; walk them at the same scope.
            # The file is flagged with parse_error regardless.
            for c in node.named_children:
                visit(c, scope, owner, in_type)
        else:
            # calls only, attributed to the enclosing owner.
            calls_in(node, owner)

    def members(body, scope, owner):
        for c in body.named_children:
            visit(c, scope, owner, True)

    visit = ctx.guarded(visit)             # bounded declaration nesting
    for child in ctx.root.named_children:
        visit(child, MODULE, None, False)
    return ctx.symbols, ctx.edges, ctx.errors()
