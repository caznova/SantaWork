"""Real tree-sitter structural extractors for C#, Swift and Rust.

Contract shared with ``structural.extract_python`` / ``extract_typescript``
--------------------------------------------------------------------------
Every extractor returns ``(symbols, edges, errors)``:

* symbol: ``(identity, name, kind, scope, line, col, end_line, end_col)``
* edge:   ``(source_identity, edge_kind, target, alias, resolution,
  line, col, detail)``
* errors: ``{}`` or ``{"parse_error": "..."}``

Coordinates (identical to the TypeScript extractor):
  ``line``/``end_line`` are 1-based source lines; ``col``/``end_col`` are
  0-based UNICODE CODE POINT columns, ``end`` exclusive.  tree-sitter
  reports BYTE columns over the UTF-8 encoding of the WHOLE file; they are
  converted with the absolute byte offset of the node, so a multibyte
  character earlier on the same line never skews the column and every
  coordinate is absolute within the whole file (files are always parsed
  as one complete program, never as fragments).

Identity: ``path::scope::kind::name@line:col`` (occurrence-exact), so
overloads, repeated ``impl`` blocks, partial classes and repeated Swift
extensions never collide.

Resolution honesty: these extractors perform SYNTAX extraction only - no
type checking, overload resolution, trait solving, macro expansion or
module/crate path resolution.  Call edges are therefore never ``exact``:
a same-file name match is ``candidate``, anything else ``unresolved`` or
``candidate`` with the reason in ``detail``.

If a grammar cannot be loaded (missing wheel or tree-sitter core with an
incompatible ABI) the language is reported ``unavailable`` with the
error; files of that language get an explicit ``parse_error`` and NO
symbols.  There is no lexical fallback.

Deep nesting: declaration visitors are recursive but bounded by
``_common.MAX_DECL_NESTING``; a deeper file is refused WHOLE with an
explicit ``parse_error`` and zero symbols/edges (never partial rows, never
an uncaught RecursionError).  Refusals are not cached.
"""
from __future__ import annotations

import threading

GRAMMAR_MODULES = {
    "csharp": "tree_sitter_c_sharp",
    "swift": "tree_sitter_swift",
    "rust": "tree_sitter_rust",
}

EXTENSIONS = {".cs": "csharp", ".swift": "swift", ".rs": "rust"}


class _Engine:
    """Lazily-imported grammars, one Parser per thread per language."""

    def __init__(self):
        self.languages: dict = {}
        self.errors: dict[str, str] = {}
        self._local = threading.local()
        try:
            from tree_sitter import Language, Parser
        except Exception as exc:  # pragma: no cover - asserted by tests
            for lang in GRAMMAR_MODULES:
                self.errors[lang] = f"tree_sitter import failed: {exc}"
            return
        self.Parser = Parser
        import importlib
        for lang, mod in GRAMMAR_MODULES.items():
            try:
                m = importlib.import_module(mod)
                language = Language(m.language())
                # Constructing a parser proves ABI compatibility with the
                # installed tree-sitter core (ABI15 grammars need >=0.25).
                Parser(language)
                self.languages[lang] = language
            except Exception as exc:
                self.errors[lang] = f"{type(exc).__name__}: {exc}"

    def available(self, lang: str) -> bool:
        return lang in self.languages

    def parser(self, lang: str):
        cache = getattr(self._local, "parsers", None)
        if cache is None:
            cache = self._local.parsers = {}
        p = cache.get(lang)
        if p is None:
            p = cache[lang] = self.Parser(self.languages[lang])
        return p


ENGINE = _Engine()


def capabilities() -> dict:
    out = {}
    for lang in GRAMMAR_MODULES:
        out[lang] = "tree_sitter" if ENGINE.available(lang) else "unavailable"
    out["grammar_errors"] = dict(ENGINE.errors) or None
    return out


def extract(path: str, text: str, language: str):
    """Dispatch to the real grammar extractor for ``language``.

    Returns ``(symbols, edges, errors, cacheable)``; ``cacheable`` is False
    when the grammar is unavailable so an environment fix is never masked by
    a cached empty payload.
    """
    if not ENGINE.available(language):
        return [], [], {"parse_error": (
            f"{language} grammar unavailable: "
            f"{ENGINE.errors.get(language, 'not loaded')}; no lexical "
            f"fallback is used")}, False
    import importlib
    from ._common import NestingLimitExceeded
    mod = importlib.import_module(f"{__name__}.{language}")
    try:
        symbols, edges, errors = mod.extract(path, text,
                                             ENGINE.parser(language))
    except NestingLimitExceeded as exc:
        # Whole-file refusal at the extraction boundary: every row the
        # aborted walk produced is discarded (no partial rows).  Not cached,
        # like the max-file-size refusal: the limit is policy.
        return [], [], {"parse_error": exc.message()}, False
    except RecursionError:
        # Backstop only (the nesting guard should fire first): the Python
        # stack depth depends on the caller, so never cache this outcome.
        return [], [], {"parse_error": (
            "extraction exceeded the Python recursion limit; whole file "
            "refused: no symbols or edges extracted (no partial rows)")}, False
    return symbols, edges, errors, True
