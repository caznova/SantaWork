"""AST-aware code chunking with bounded fallback and exact provenance.

Python uses the real `ast` module (function/class granularity). Other
languages use a brace/indent-aware heuristic that groups declarations
instead of emitting the benchmark's over-fragmented one-line chunks:
tiny adjacent chunks are merged up to MIN_CHARS so a bare `def x(): ...`
or a lone `};` never becomes its own vector.

Provenance is exact and reconstructible: every chunk carries
path + start_line + start_col + end_line + end_col + content hash.
`slice_lines()` reproduces the chunk text byte-for-byte from the file,
including chunks that begin or end in the MIDDLE of a very long line.

MAX_CHARS is a hard invariant, not a hope: `_split_region` cuts *inside*
a line when a single line exceeds the window, so a 270 KB minified JSON
line can never reach the embedding model as one chunk.
"""
from __future__ import annotations

import ast
import hashlib

MIN_CHARS = 200        # merge chunks smaller than this with neighbours
MAX_CHARS = 6000       # hard split ceiling (embedding guard) — invariant
SOFT_MAX = 4000        # target window size used when splitting

CODE_EXT = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".c",
    ".h", ".cc", ".cpp", ".hpp", ".cs", ".rb", ".php", ".swift", ".m", ".mm",
    ".sh", ".bash", ".sql", ".lua", ".vue", ".svelte",
}
TEXT_EXT = {".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg"}


def hash_chunk(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def slice_lines(lines: list[str], sl: int, sc: int, el: int, ec: int) -> str:
    """Exact text for [ (sl,sc) , (el,ec) ) using 1-based lines, 0-based cols.

    `ec` is exclusive within line `el`. This is the inverse of the
    provenance recorded on every chunk.
    """
    if sl == el:
        return lines[sl - 1][sc:ec]
    parts = [lines[sl - 1][sc:]]
    parts.extend(lines[sl:el - 1])
    parts.append(lines[el - 1][:ec])
    return "\n".join(parts)


def _split_region(lines: list[str], start: int, end: int) -> list[tuple[int, int, int, int]]:
    """Cut [start,end] into windows of at most ~SOFT_MAX chars.

    Cuts at line boundaries when possible and INSIDE a line when a single
    line is longer than the window. Always makes forward progress, so the
    returned windows cover the region exactly once with no loss.
    """
    out: list[tuple[int, int, int, int]] = []
    sl, sc = start, 0      # window start
    cl, cc = start, 0      # cursor
    size = 0
    while cl <= end:
        if size >= SOFT_MAX:
            out.append((sl, sc, cl, cc))
            sl, sc, size = cl, cc, 0
            continue
        rem = len(lines[cl - 1]) - cc
        avail = SOFT_MAX - size
        if rem > avail:
            cut = cc + avail            # hard cut inside this line
            out.append((sl, sc, cl, cut))
            sl, sc, cc, size = cl, cut, cut, 0
            continue
        size += rem
        cc += rem
        if cl == end:
            out.append((sl, sc, cl, cc))
            break
        size += 1                       # the newline we are about to cross
        cl += 1
        cc = 0
    return _rebalance_tail(lines, out)


def _advance(lines: list[str], ln: int, col: int, n: int) -> tuple[int, int]:
    """Position n chars after (ln, col); each crossed newline counts as 1."""
    while n > len(lines[ln - 1]) - col:
        n -= len(lines[ln - 1]) - col + 1
        ln, col = ln + 1, 0
    return ln, col + n


def _rebalance_tail(lines: list[str], wins: list[tuple[int, int, int, int]]
                    ) -> list[tuple[int, int, int, int]]:
    """A final window shorter than MIN_CHARS (e.g. the `',\\n]` closing an
    oversized literal) would become its own near-empty vector that neither
    _merge_small nor _absorb_tiny can place next to large neighbours.
    Merge it into the previous window when the union fits MAX_CHARS,
    otherwise move the shared boundary so the union splits evenly. Only the
    boundary between the last two windows changes, so coverage stays exact
    and gap-free and the result is a pure function of the input."""
    if len(wins) < 2:
        return wins
    psl, psc, _, _ = wins[-2]
    _, _, tel, tec = wins[-1]
    tail = len(slice_lines(lines, *wins[-1]))
    if tail >= MIN_CHARS:
        return wins
    total = len(slice_lines(lines, psl, psc, tel, tec))
    if total <= MAX_CHARS:
        return wins[:-2] + [(psl, psc, tel, tec)]
    bl, bc = _advance(lines, psl, psc, total - total // 2)
    return wins[:-2] + [(psl, psc, bl, bc), (bl, bc, tel, tec)]


def _emit(lines: list[str], start: int, end: int, kind: str, name: str) -> list[dict]:
    """Emit [start,end] (1-based inclusive), hard-splitting oversize regions.

    Result chunks always satisfy len(text) <= MAX_CHARS.
    """
    if start > end:
        return []
    end_col = len(lines[end - 1])
    body = slice_lines(lines, start, 0, end, end_col)
    if len(body) <= MAX_CHARS:
        return [{"start_line": start, "start_col": 0, "end_line": end,
                 "end_col": end_col, "kind": kind, "name": name,
                 "text": body, "part": 0, "parts": 1}]
    wins = _split_region(lines, start, end)
    out = []
    for idx, (sl, sc, el, ec) in enumerate(wins):
        txt = slice_lines(lines, sl, sc, el, ec)
        if not txt:
            continue
        out.append({"start_line": sl, "start_col": sc, "end_line": el,
                    "end_col": ec, "kind": kind + "_part", "name": name,
                    "text": txt, "part": idx, "parts": len(wins)})
    return out


def _is_whole_line(c: dict, lines: list[str]) -> bool:
    return c.get("start_col", 0) == 0 and c.get("end_col") == len(lines[c["end_line"] - 1])


def _merge_small(chunks: list[dict], lines: list[str]) -> list[dict]:
    """Coalesce adjacent tiny chunks so one-line declarations don't get
    their own vector (a known weakness of naive splitters).

    Only whole-line chunks are merge candidates: an intra-line split part
    must keep its exact column provenance.
    """
    if not chunks:
        return []
    chunks = sorted(chunks, key=lambda c: (c["start_line"], c.get("start_col", 0)))
    out: list[dict] = []
    for c in chunks:
        if out:
            prev = out[-1]
            joined = prev["end_line"] - prev["start_line"] + c["end_line"] - c["start_line"]
            if (_is_whole_line(prev, lines) and _is_whole_line(c, lines)
                    and (len(prev["text"]) < MIN_CHARS or len(c["text"]) < MIN_CHARS)
                    and len(prev["text"]) + len(c["text"]) <= SOFT_MAX
                    and c["start_line"] - prev["end_line"] <= 3
                    and joined < 400):
                prev["end_line"] = c["end_line"]
                prev["end_col"] = len(lines[c["end_line"] - 1])
                prev["text"] = slice_lines(lines, prev["start_line"], 0,
                                           prev["end_line"], prev["end_col"])
                prev["name"] = f'{prev["name"]},{c["name"]}'.strip(",")[:120]
                prev["kind"] = "group"
                continue
        out.append(dict(c))
    return out


def _absorb_tiny(chunks: list[dict], lines: list[str]) -> list[dict]:
    """Absorb tiny whole-line chunks that _merge_small cannot merge.

    A lone short line (e.g. a section comment) sandwiched between two large
    adjacent chunks fails both _merge_small guards (combined size > SOFT_MAX,
    joined line span >= 400) and would become its own vector. Extend the
    neighbour's provenance over the tiny run instead: the neighbour keeps
    its identity, kind and size class; the fragment keeps exact provenance
    through the neighbour's widened line/col range and no text is dropped.
    """
    for i, c in enumerate(chunks):
        if len(c["text"]) >= 80 or not _is_whole_line(c, lines):
            continue
        prev = chunks[i - 1] if i else None
        nxt = chunks[i + 1] if i + 1 < len(chunks) else None
        for n in (prev, nxt):
            if n is None:
                continue
            adjacent = (n["end_line"] < c["start_line"]
                        and c["start_line"] - n["end_line"] <= 3) or \
                       (n["start_line"] > c["end_line"]
                        and n["start_line"] - c["end_line"] <= 3)
            if not adjacent or not _is_whole_line(n, lines):
                continue
            if n["end_line"] < c["start_line"]:
                new_end_col = len(lines[c["end_line"] - 1])
                new_text = slice_lines(lines, n["start_line"], n["start_col"],
                                       c["end_line"], new_end_col)
                if len(new_text) <= MAX_CHARS:
                    n["end_line"], n["end_col"] = c["end_line"], new_end_col
                    n["text"] = new_text
                    chunks.pop(i)
                    return _absorb_tiny(chunks, lines)
            else:
                new_text = slice_lines(lines, c["start_line"], 0,
                                       n["end_line"], n["end_col"])
                if len(new_text) <= MAX_CHARS:
                    n["start_line"], n["start_col"] = c["start_line"], 0
                    n["text"] = new_text
                    chunks.pop(i)
                    return _absorb_tiny(chunks, lines)
    return chunks


def chunk_python(text: str) -> list[dict] | None:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None  # caller falls back — never silently drop the file
    lines = text.split("\n")
    chunks: list[dict] = []
    covered: set[int] = set()

    def walk(node, prefix=""):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                s = min([child.lineno] + [d.lineno for d in child.decorator_list])
                e = getattr(child, "end_lineno", s)
                name = f"{prefix}{child.name}"
                if isinstance(child, ast.ClassDef):
                    inner = [g for g in ast.iter_child_nodes(child)
                             if isinstance(g, (ast.FunctionDef, ast.AsyncFunctionDef))]
                    if inner and (e - s) > 60:
                        head_end = min(min([m.lineno] + [d.lineno for d in m.decorator_list])
                                       for m in inner) - 1
                        if head_end >= s:
                            chunks.extend(_emit(lines, s, head_end, "class_header", name))
                            covered.update(range(s, head_end + 1))
                        walk(child, prefix=name + ".")
                        continue
                chunks.extend(_emit(lines, s, e, type(child).__name__, name))
                covered.update(range(s, e + 1))

    walk(tree)
    # module-level remainder (imports, constants) as contiguous runs
    run: list[int] = []
    for i in range(1, len(lines) + 1):
        if i in covered or not lines[i - 1].strip():
            if run:
                chunks.extend(_emit(lines, run[0], run[-1], "module", "<module>"))
                run = []
        else:
            run.append(i)
    if run:
        chunks.extend(_emit(lines, run[0], run[-1], "module", "<module>"))
    return _absorb_tiny(_merge_small(chunks, lines), lines)


_DECL_HINT = ("function", "func ", "class ", "def ", "impl ", "struct ", "export ",
              "public ", "private ", "protected ", "const ", "interface ", "type ",
              "fn ", "var ", "let ", "async ")


def chunk_generic(text: str) -> list[dict]:
    """Brace/indent heuristic: start a new chunk at a top-level declaration,
    but only once the current chunk is big enough to be worth a vector."""
    lines = text.split("\n")
    chunks: list[dict] = []
    start = 1
    depth = 0
    size = 0
    for i, ln in enumerate(lines, 1):
        stripped = ln.strip()
        at_top = depth == 0
        is_decl = at_top and any(stripped.startswith(h) or f" {h}" in stripped[:40]
                                 for h in _DECL_HINT)
        if is_decl and size >= MIN_CHARS and i > start:
            chunks.extend(_emit(lines, start, i - 1, "block", ""))
            start, size = i, 0
        depth += ln.count("{") - ln.count("}")
        depth = max(depth, 0)
        size += len(ln) + 1
        if size >= SOFT_MAX and at_top:
            chunks.extend(_emit(lines, start, i, "block", ""))
            start, size = i + 1, 0
    if start <= len(lines):
        chunks.extend(_emit(lines, start, len(lines), "block", ""))
    return _absorb_tiny(_merge_small([c for c in chunks if c["text"].strip()], lines), lines)


def chunk_file(rel_path: str, text: str) -> list[dict]:
    """Return provenance-carrying chunks. Never returns [] for non-empty
    input — a parse failure degrades to the generic splitter. Every chunk
    satisfies len(text) <= MAX_CHARS."""
    if not text.strip():
        return []
    ext = ("." + rel_path.rsplit(".", 1)[-1].lower()) if "." in rel_path else ""
    chunks = None
    strategy = "generic"
    if ext == ".py":
        chunks = chunk_python(text)
        if chunks is not None:
            strategy = "python_ast"
    if not chunks:
        chunks = chunk_generic(text)
        strategy = strategy if chunks and strategy == "python_ast" else "generic"
    lines = text.split("\n")
    out = []
    for c in chunks:
        if not c["text"].strip():
            continue
        # Defence in depth: nothing oversize may escape, whatever produced it.
        if len(c["text"]) > MAX_CHARS:
            for w in _split_region(lines, c["start_line"], c["end_line"]):
                sub = slice_lines(lines, *w)
                if sub.strip():
                    out.append(_finish(rel_path, {
                        "start_line": w[0], "start_col": w[1], "end_line": w[2],
                        "end_col": w[3], "kind": c["kind"] + "_part",
                        "name": c.get("name", ""), "text": sub}, strategy))
            continue
        out.append(_finish(rel_path, c, strategy))
    return out


def _finish(rel_path: str, c: dict, strategy: str) -> dict:
    return {
        "path": rel_path,
        "start_line": c["start_line"],
        "start_col": c.get("start_col", 0),
        "end_line": c["end_line"],
        "end_col": c["end_col"],
        "kind": c["kind"],
        "name": c.get("name", ""),
        "strategy": strategy,
        "text": c["text"],
        "chunk_hash": hash_chunk(c["text"]),
    }
