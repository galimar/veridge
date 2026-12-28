"""Build the unified project graph: files, symbols, areas, decisions, sessions.

Edges produced:

* ``defines``    file -> symbol it declares (Python; other langs via the optional extra)
* ``imports``    code -> code at the file level (Python via ``ast``, JS/TS best-effort)
* ``calls``      symbol -> symbol, resolved within the project (a real call graph)
* ``references`` doc -> file (markdown link / wikilink / path-in-prose)
* ``mentions``   doc -> decision
* ``belongs_to`` file -> area
* ``touches``    session(commit) -> file

Reference resolution is conservative: a reference is flagged *broken* only when an
intentional link points inside the project and cannot be found, so the gate stays honest.
The project is never modified.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import lru_cache
from hashlib import blake2b
from pathlib import Path
from typing import NamedTuple

from veridge import laravel, treesitter
from veridge.aliases import load_aliases
from veridge.classify import classify
from veridge.model import Edge, EdgeType, Graph, Kind, Node
from veridge.parse_docs import extract_decisions, extract_references
from veridge.parse_python import PyImport, parse_python
from veridge.store import MAX_FILE_BYTES, content_signature, normalize_newlines
from veridge.walk import iter_files

AREA_ROOT = "(root)"
_MAX_READ_BYTES = MAX_FILE_BYTES
# Files whose imports are scanned with the JS regex (Vue's <script> imports count too).
_JS_EXTS = {".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs"}
_JS_IMPORT_EXTS = _JS_EXTS | {".vue"}
# Files we extract symbols from via tree-sitter (only when the extra is installed); incl. .vue.
_TS_EXTS = treesitter.SYMBOL_EXTS
_DOC_REF_EXTS = {".md", ".markdown", ".rst", ".txt", ".html", ".htm", ".adoc"}
_JS_RESOLVE_ORDER = ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue",
                     "/index.ts", "/index.js", "/index.vue")
# TS/ESM (NodeNext) writes the runtime extension in specifiers — `./x.js` means `./x.ts`.
_JS_RUNTIME_EXTS = {".js", ".jsx", ".mjs", ".cjs"}
# Where a workspace/monorepo package's source entry typically lives (joined onto the pkg dir).
_PKG_ENTRY_BASES = ("src/index", "index", "src", "")
# Capture any specifier; the resolver decides (relative -> path, alias -> tsconfig, else drop).
_JS_IMPORT_RE = re.compile(
    r"""(?:import\s[^'"]*?from\s*|import\s*|export\s[^'"]*?from\s*|require\(\s*)['"]([^'"]+)['"]"""
)


class _Sym(NamedTuple):
    """A symbol as the assembler needs it — same shape for Python (ast) and tree-sitter."""
    name: str
    qualname: str
    kind: str
    lineno: int
    calls: list


class _Imp(NamedTuple):
    """A Python import statement, as :class:`veridge.parse_python.PyImport`."""
    level: int
    module: str | None
    names: tuple


@dataclass
class FileExtract:
    """Per-file parse results, independent of every other file — so cacheable by content signature.

    Cross-file resolution (imports to targets, calls, references, Laravel wiring) is deliberately
    *not* here; it runs later in :func:`_assemble`, which always sees the whole file set. That split
    is what lets an incremental rebuild reuse this record for an unchanged file and still produce a
    graph identical to a full rebuild.
    """
    symbols: list = field(default_factory=list)        # list[_Sym]
    py_imports: list = field(default_factory=list)      # list[_Imp]
    js_specs: list = field(default_factory=list)        # raw import-specifier strings
    doc_refs: list = field(default_factory=list)        # list[(target, kind)]
    decisions: list = field(default_factory=list)       # decision ids
    laravel_routes: list = field(default_factory=list)  # class names referenced in a route file
    laravel_events: list = field(default_factory=list)  # (event, [listeners]) pairs

    def to_dict(self) -> dict:
        return {
            "symbols": [[s.name, s.qualname, s.kind, s.lineno, list(s.calls)]
                        for s in self.symbols],
            "py_imports": [[i.level, i.module, list(i.names)] for i in self.py_imports],
            "js_specs": list(self.js_specs),
            "doc_refs": [[t, k] for t, k in self.doc_refs],
            "decisions": list(self.decisions),
            "laravel_routes": list(self.laravel_routes),
            "laravel_events": [[ev, list(ls)] for ev, ls in self.laravel_events],
        }

    @classmethod
    def from_dict(cls, d: dict) -> FileExtract:
        # Strict keys: a malformed entry raises (KeyError/TypeError/ValueError) and the caller
        # drops it, re-extracting that file — never silently reusing it as an empty extract.
        return cls(
            symbols=[_Sym(n, q, k, ln, list(c)) for n, q, k, ln, c in d["symbols"]],
            py_imports=[_Imp(lv, m, tuple(ns)) for lv, m, ns in d["py_imports"]],
            js_specs=list(d["js_specs"]),
            doc_refs=[(t, k) for t, k in d["doc_refs"]],
            decisions=list(d["decisions"]),
            laravel_routes=list(d["laravel_routes"]),
            laravel_events=[(ev, list(ls)) for ev, ls in d["laravel_events"]],
        )


def _ext(name: str) -> str:
    return os.path.splitext(name)[1].lower()


def _top_area(rel: str) -> str:
    return rel.split("/", 1)[0] if "/" in rel else AREA_ROOT


def _read_text(path: Path) -> str | None:
    try:
        if path.stat().st_size > _MAX_READ_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None


def _read_bytes(path: Path) -> bytes | None:
    try:
        if path.stat().st_size > _MAX_READ_BYTES:
            return None
        return path.read_bytes()
    except OSError:
        return None


def _python_module_map(py_files: list[str]) -> dict[str, str]:
    """Map dotted module/package name -> file, packages winning over same-named modules."""
    modules: dict[str, str] = {}
    for rel in py_files:
        dotted = rel[:-3].replace("/", ".")           # strip ".py", turn the path into a name
        if dotted == "__init__":
            continue                                  # a root __init__ names no module
        if dotted.endswith(".__init__"):
            modules[dotted[: -len(".__init__")]] = rel   # package: set unconditionally (wins)
        else:
            modules.setdefault(dotted, rel)           # module: never shadow a package
    return modules


def _py_candidates(imp: PyImport, from_rel: str) -> Iterator[str]:
    """Yield the dotted names an import statement could resolve to (absolute or relative)."""
    package = from_rel[:-3].split("/")[:-1]           # package path of the importing module
    if imp.level == 0:
        if imp.module:
            yield imp.module
            for name in imp.names:
                yield f"{imp.module}.{name}"
        return
    keep = len(package) - (imp.level - 1)
    if keep < 0:
        return                                        # relative import climbs above the root
    prefix = package[:keep] + (imp.module.split(".") if imp.module else [])
    if imp.module:
        yield ".".join(prefix)
    for name in imp.names:
        yield ".".join(prefix + [name])


def _resolve_py(imp: PyImport, from_rel: str, module_map: dict[str, str]) -> list[str]:
    """Resolve one import to the internal files it targets (deduped, never itself)."""
    out: list[str] = []
    for cand in _py_candidates(imp, from_rel):
        target = module_map.get(cand)
        if target and target != from_rel and target not in out:
            out.append(target)
    return out


def _try_js_suffixes(base: str, from_rel: str, node_ids: set[str]) -> str | None:
    for suffix in _JS_RESOLVE_ORDER:
        candidate = base + suffix
        if candidate != from_rel and candidate in node_ids:
            return candidate
    return None


def _resolve_rel_base(base: str, from_rel: str, node_ids: set[str]) -> str | None:
    """Resolve a relative base, honouring the TS/ESM ``.js``-means-``.ts`` convention."""
    hit = _try_js_suffixes(base, from_rel, node_ids)
    if hit:
        return hit
    stem, ext = posixpath.splitext(base)                 # "./x.js" -> "./x" -> "./x.ts"
    if ext in _JS_RUNTIME_EXTS:
        return _try_js_suffixes(stem, from_rel, node_ids)
    return None


def _match_package(spec: str, packages: dict[str, str]) -> tuple[str, str] | None:
    """Longest package name (from a package.json ``name``) that ``spec`` imports, + subpath."""
    best: str | None = None
    for name in packages:
        if spec != name and not spec.startswith(name + "/"):
            continue
        if best is None or len(name) > len(best):
            best = name
    if best is None:
        return None
    return packages[best], spec[len(best):].lstrip("/")


def _resolve_js(spec: str, from_rel: str, node_ids: set[str],
                aliases: list[tuple[str, str]], packages: dict[str, str]) -> str | None:
    """Resolve a JS/TS/Vue import specifier: relative (``./``), tsconfig alias (``@/…``),
    or a **workspace/monorepo package** (``@scope/pkg`` resolved via its package.json name)."""
    if spec.startswith("."):
        base = posixpath.normpath(posixpath.join(posixpath.dirname(from_rel), spec))
        return _resolve_rel_base(base, from_rel, node_ids)
    for prefix, target in aliases:                       # longest prefix first
        if spec.startswith(prefix):
            base = posixpath.normpath(f"{target}/{spec[len(prefix):]}")
            hit = _resolve_rel_base(base, from_rel, node_ids)
            if hit:
                return hit
    matched = _match_package(spec, packages)             # npm/yarn/pnpm workspace import
    if matched is not None:
        pkg_dir, sub = matched
        root = pkg_dir or "."                            # a root-level package.json maps "" -> "."
        if sub:
            base = posixpath.normpath(posixpath.join(root, sub))
            return _resolve_rel_base(base, from_rel, node_ids)
        for entry in _PKG_ENTRY_BASES:                   # bare package import -> its source entry
            base = posixpath.normpath(posixpath.join(root, entry))
            hit = _try_js_suffixes(base, from_rel, node_ids)
            if hit:
                return hit
    return None


def _build_package_map(root_p: Path, rels: list[str]) -> dict[str, str]:
    """Map each workspace package ``name`` (from its package.json) to its directory rel."""
    out: dict[str, str] = {}
    for rel in rels:
        if rel.rsplit("/", 1)[-1] != "package.json":
            continue
        text = _read_text(root_p / rel)
        if not text:
            continue
        try:
            name = json.loads(text).get("name")
        except Exception:  # a malformed package.json must never abort indexing
            name = None
        if isinstance(name, str) and name:
            out[name] = rel.rsplit("/", 1)[0] if "/" in rel else ""
    return out


def _is_external(target: str) -> bool:
    """True for URLs, UNC paths (``//host``), and Windows drive paths (``C:/...``)."""
    return (
        "://" in target
        or target.startswith("//")
        or (len(target) >= 2 and target[1] == ":" and target[0].isalpha())
    )


def _unique_hit(index: dict[str, list[str]], key: str, exclude: str) -> str | None:
    hits = [i for i in index.get(key, ()) if i != exclude]
    return hits[0] if len(hits) == 1 else None


def _resolve_ref(
    target: str, kind: str, from_rel: str, node_ids: set[str],
    basename_index: dict[str, list[str]], stem_index: dict[str, list[str]],
    dir_set: set[str],
) -> tuple[str | None, bool]:
    """Resolve a documentation reference to a file id. Returns ``(resolved_or_None, is_broken)``."""
    if not target:
        return None, False
    as_relative = posixpath.normpath(posixpath.join(posixpath.dirname(from_rel), target))
    as_rooted = posixpath.normpath(target.lstrip("/"))
    for candidate in (as_relative, as_rooted):
        if candidate in node_ids:
            return (None if candidate == from_rel else candidate), False

    base = target.rsplit("/", 1)[-1]
    stem = base.rsplit(".", 1)[0] if "." in base else base
    for index, key in ((basename_index, base), (stem_index, stem)):
        hit = _unique_hit(index, key, from_rel)
        if hit:
            return hit, False

    # Unresolved: a bare prose path, an external/up-and-out target, or a bare concept wikilink
    # is just noise; only an intentional in-project link/wikilink that misses is truly broken.
    if kind == "path" or _is_external(target):
        return None, False
    if as_relative.startswith("../") or as_rooted.startswith("../"):
        return None, False
    if as_relative in dir_set or as_rooted in dir_set:   # a link to a real directory is valid
        return None, False
    if kind == "wikilink" and "/" not in target and "." not in base:
        return None, False
    return None, True


def _add_symbols(g: Graph, rel: str, symbols, sym_index: dict[str, list[str]],
                 file_syms: dict[str, list[str]],
                 pending_calls: list[tuple[str, str, list[str]]]) -> None:
    """Add symbol nodes + ``defines`` edges, and index names/calls for the call graph.

    ``symbols`` items only need ``.name/.qualname/.kind/.lineno/.calls`` — satisfied by both
    :class:`veridge.parse_python.PySymbol` and :class:`veridge.treesitter.Symbol`, so every
    language flows through this one path.
    """
    for s in symbols:
        sid = f"{rel}#{s.qualname}"
        g.add_node(Node(id=sid, kind=Kind.SYMBOL, label=s.qualname, path=rel,
                        meta={"line": s.lineno, "symbol": s.kind}))
        g.add_edge(Edge(rel, sid, EdgeType.DEFINES))
        sym_index.setdefault(s.name, []).append(sid)
        file_syms.setdefault(rel, []).append(sid)
        if s.calls:
            pending_calls.append((sid, rel, s.calls))


def _wire_laravel(g: Graph, extracts: dict[str, FileExtract],
                  sym_index: dict[str, list[str]]) -> None:
    """Add `references` edges for Laravel route->controller and event->listener wiring."""
    def class_sym(name: str) -> str | None:
        ids = [i for i in sym_index.get(name, ())
               if g.nodes.get(i) is not None and g.nodes[i].meta.get("symbol") == "class"]
        return ids[0] if len(ids) == 1 else None

    for rel, fe in extracts.items():
        for name in fe.laravel_routes:
            tgt = class_sym(name)
            if tgt:
                g.add_edge(Edge(rel, tgt, EdgeType.REFERENCES))
        for event, listeners in fe.laravel_events:
            ev = class_sym(event)
            if ev is None:
                continue
            for lname in listeners:
                ln = class_sym(lname)
                if ln and ln != ev:
                    # listener depends on (handles) the event -> impact(event) finds it
                    g.add_edge(Edge(ln, ev, EdgeType.REFERENCES))


def _file_categories(ext: str) -> tuple[bool, bool, bool, bool]:
    """``(is_py, is_js_imports, is_ts, is_doc)`` for a file extension."""
    return (ext == ".py",
            ext in _JS_IMPORT_EXTS,
            ext in _TS_EXTS and treesitter.available(),
            ext in _DOC_REF_EXTS)


def _extract_file(rel: str, ext: str, text: str) -> FileExtract:
    """Parse one file into a :class:`FileExtract` — no cross-file work, so it is cacheable."""
    is_py, is_js_imports, is_ts, is_doc = _file_categories(ext)
    fe = FileExtract()
    if ext == ".php" and laravel.is_wiring_file(rel):
        if laravel.is_route_file(rel):
            fe.laravel_routes = laravel.route_class_refs(text)
        elif laravel.is_event_provider(rel):
            fe.laravel_events = laravel.event_listener_pairs(text)
    if is_py:
        mod = parse_python(text)
        fe.py_imports = [_Imp(i.level, i.module, i.names) for i in mod.imports]
        fe.symbols = [_Sym(s.name, s.qualname, s.kind, s.lineno, s.calls) for s in mod.symbols]
    else:
        if is_ts:  # symbols + call graph for JS/TS/Go/Rust/Java/PHP, and Vue <script>
            syms = treesitter.extract_symbols(ext, text)
            if syms:
                fe.symbols = [_Sym(s.name, s.qualname, s.kind, s.lineno, s.calls) for s in syms]
        if is_js_imports:  # import specifiers; resolved to files later, in assembly
            fe.js_specs = [m.group(1) for m in _JS_IMPORT_RE.finditer(text)]
    if is_doc:
        fe.doc_refs = list(extract_references(text, html=ext in (".html", ".htm")))
        fe.decisions = list(extract_decisions(text))
    return fe


def _extract_all(root_p: Path, rels: list[str], *, signatures: dict[str, str] | None = None,
                 prev: dict[str, tuple[str, FileExtract]] | None = None,
                 ) -> tuple[dict[str, FileExtract], dict[str, str]]:
    """Extract every code/doc file to a :class:`FileExtract`, in ``rels`` order.

    Returns ``(extracts, read_sigs)`` where ``read_sigs[rel]`` is a **content** signature of the
    exact bytes the extract was produced from — so the cache can store a (signature, extract) pair
    that is always self-consistent (no time-of-check/time-of-use skew).

    A cached ``prev`` extract is reused, and the file not re-read, only when the current
    ``signatures[rel]`` is a content signature (``c:``) equal to the one stored with that extract.
    A stat signature (``d:``) is never a basis for reuse, so a size+mtime-preserving content change
    can never serve a stale extract. With no ``signatures``/``prev`` everything is read fresh.
    """
    prev = prev or {}
    extracts: dict[str, FileExtract] = {}
    read_sigs: dict[str, str] = {}
    for rel in rels:
        ext = _ext(rel)
        if not any(_file_categories(ext)):
            continue
        sig = signatures.get(rel) if signatures else None
        cached = prev.get(rel)
        if (cached is not None and sig is not None and sig.startswith("c:")
                and cached[0] == sig):
            extracts[rel], read_sigs[rel] = cached[1], cached[0]   # reuse; file not re-read
            continue
        raw = _read_bytes(root_p / rel)
        if raw is None:
            continue
        read_sigs[rel] = content_signature(raw)                   # signature of the bytes we parse
        # Parse the SAME newline-normalised bytes the signature is taken over, so the extract is a
        # pure function of the signature (and matches a universal-newline text read).
        extracts[rel] = _extract_file(rel, ext, normalize_newlines(raw).decode("utf-8", "ignore"))
    return extracts, read_sigs


def _assemble(root_p: Path, rels: list[str], extracts: dict[str, FileExtract],
              project: str | None, sessions: bool) -> Graph:
    """Build the full graph from the per-file extracts. All cross-file resolution lives here, so
    the result is identical whether an extract was read fresh or reused from the cache."""
    g = Graph(project=project or root_p.name)

    # 1. File nodes + areas.
    areas: set[str] = set()
    for rel in rels:
        node = Node(id=rel, kind=Kind.FILE, label=rel.rsplit("/", 1)[-1],
                    path=rel, category=classify(rel))
        try:
            node.meta["size"] = (root_p / rel).stat().st_size
        except OSError:
            pass
        g.add_node(node)
        areas.add(_top_area(rel))
    for area in sorted(areas):
        g.add_node(Node(id=f"area:{area}", kind=Kind.AREA, label=area))
    for rel in rels:
        g.add_edge(Edge(rel, f"area:{_top_area(rel)}", EdgeType.BELONGS_TO))

    # 2. Resolution indexes (a snapshot of file/area ids — imports resolve to files, not symbols).
    node_ids = set(g.nodes.keys())
    basename_index: dict[str, list[str]] = {}
    stem_index: dict[str, list[str]] = {}
    dir_set: set[str] = set()                      # every directory holding a file (for ref checks)
    for rel in rels:
        base = rel.rsplit("/", 1)[-1]
        basename_index.setdefault(base, []).append(rel)
        stem = base.rsplit(".", 1)[0] if "." in base else base
        stem_index.setdefault(stem, []).append(rel)
        parts = rel.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            dir_set.add("/".join(parts[:i]))
    module_map = _python_module_map([r for r in rels if _ext(r) == ".py"])
    alias_rules = load_aliases(root_p)            # JS/TS/Vue import aliases (@/, ~, tsconfig paths)
    package_map = _build_package_map(root_p, rels)  # workspace/monorepo package name -> dir

    # 3. Symbols + edges, from each file's extract (in `rels` order).
    sym_index: dict[str, list[str]] = {}          # simple name -> [symbol ids]
    file_syms: dict[str, list[str]] = {}          # file rel -> [symbol ids in it]
    pending_calls: list[tuple[str, str, list[str]]] = []
    for rel in rels:
        fe = extracts.get(rel)
        if fe is None:
            continue
        _add_symbols(g, rel, fe.symbols, sym_index, file_syms, pending_calls)
        for imp in fe.py_imports:
            for tgt in _resolve_py(imp, rel, module_map):
                g.add_edge(Edge(rel, tgt, EdgeType.IMPORTS))
        for spec in fe.js_specs:
            tgt = _resolve_js(spec, rel, node_ids, alias_rules, package_map)
            if tgt:
                g.add_edge(Edge(rel, tgt, EdgeType.IMPORTS))
        broken: list[str] = []
        for target, kind in fe.doc_refs:
            resolved, is_broken = _resolve_ref(
                target, kind, rel, node_ids, basename_index, stem_index, dir_set)
            if resolved:
                g.add_edge(Edge(rel, resolved, EdgeType.REFERENCES))
            elif is_broken:
                broken.append(target)
        if broken:
            g.nodes[rel].meta["broken_refs"] = broken
        for did in fe.decisions:
            nid = f"decision:{did}"
            if nid not in g.nodes:
                g.add_node(Node(id=nid, kind=Kind.DECISION, label=did,
                                description=f"decision {did}"))
            g.add_edge(Edge(rel, nid, EdgeType.MENTIONS))

    # 4. Resolve symbol calls to a real call graph (same-file first, then project-unique).
    local_by_rel: dict[str, set[str]] = {}         # one per-file symbol set, not one per function
    for owner, rel, calls in pending_calls:
        local = local_by_rel.get(rel)
        if local is None:
            local = local_by_rel[rel] = set(file_syms.get(rel, []))
        for name in calls:
            cands = sym_index.get(name, [])
            target = next((c for c in cands if c in local), None)
            if target is None and len(cands) == 1:
                target = cands[0]
            if target and target != owner:
                g.add_edge(Edge(owner, target, EdgeType.CALLS))

    # 4b. Laravel wiring (best-effort): routes -> controllers, events -> listeners. The links are
    #     `references` edges to the resolved class symbol, so impact/focus follow them too.
    _wire_laravel(g, extracts, sym_index)

    # 5. Sessions from git (optional, best-effort, read-only).
    if sessions:
        from veridge.sessions import add_sessions
        add_sessions(g, root_p)

    # 6. Descriptions (after edges, so inbound counts are available).
    _describe(g)
    return g


def build_graph(root: str | os.PathLike[str], *, project: str | None = None,
                _rels: list[str] | None = None, sessions: bool = True) -> Graph:
    """Index ``root`` into a graph, reading every file. Never modifies the project.

    For a fast rebuild that reuses unchanged files from the cache, see :func:`build_cached`.
    """
    root_p = Path(root).resolve()
    if not root_p.is_dir():
        raise NotADirectoryError(f"not a directory: {root_p}")
    rels = _rels if _rels is not None else iter_files(root_p)
    extracts, _ = _extract_all(root_p, rels)
    return _assemble(root_p, rels, extracts, project, sessions)


_CACHE_FORMAT = 2


@lru_cache(maxsize=1)
def _extract_fingerprint() -> str:
    """A fingerprint of everything that can change extraction output at a fixed Veridge version:
    the parser/extractor source and the installed tree-sitter grammar pack. Any change here
    invalidates the cache, so an editable/unreleased edit or a grammar-pack upgrade can never
    reuse stale extracts."""
    from importlib import metadata

    from veridge import aliases, parse_docs, parse_python
    h = blake2b(digest_size=12)
    for mod in (parse_python, parse_docs, treesitter, laravel, aliases):
        try:
            h.update(Path(mod.__file__).read_bytes())
        except OSError:
            pass
    h.update(Path(__file__).read_bytes())          # this module holds _extract_file + FileExtract
    try:
        h.update(metadata.version("tree-sitter-language-pack").encode())
    except Exception:
        pass
    return h.hexdigest()


def _load_prev_extracts(root_p: Path) -> dict[str, tuple[str, FileExtract]]:
    """Cached ``{rel: (content_signature, extract)}``, or empty if absent or built by a different
    cache format, Veridge version, parser availability, or extractor fingerprint — any of which
    forces a full rebuild rather than risk reusing stale extracts."""
    from veridge import __version__, store
    cache = store.load_cache(root_p)
    if (not isinstance(cache, dict) or cache.get("format") != _CACHE_FORMAT
            or cache.get("veridge") != __version__
            or cache.get("treesitter") != treesitter.available()
            or cache.get("fingerprint") != _extract_fingerprint()):
        return {}
    files = cache.get("files")
    if not isinstance(files, dict):                # a malformed cache degrades to a full rebuild
        return {}
    out: dict[str, tuple[str, FileExtract]] = {}
    for rel, entry in files.items():
        try:
            out[rel] = (entry["sig"], FileExtract.from_dict(entry["extract"]))
        except (KeyError, TypeError, ValueError):
            continue                               # a corrupt entry just means re-extract that file
    return out


def _save_extracts(root_p: Path, extracts: dict[str, FileExtract],
                   read_sigs: dict[str, str]) -> None:
    """Persist each extract paired with the content signature of the exact bytes it came from."""
    from veridge import __version__, store
    files = {rel: {"sig": read_sigs[rel], "extract": fe.to_dict()}
             for rel, fe in extracts.items() if read_sigs.get(rel) is not None}
    store.save_cache(root_p, {"format": _CACHE_FORMAT, "veridge": __version__,
                              "treesitter": treesitter.available(),
                              "fingerprint": _extract_fingerprint(), "files": files})


def build_cached(root: str | os.PathLike[str], *, project: str | None = None,
                 _rels: list[str] | None = None, sessions: bool = True,
                 signatures: dict[str, str]) -> Graph:
    """Like :func:`build_graph`, but reuse cached extracts for files whose content is unchanged.

    ``signatures`` is the freshness manifest (``{rel: signature}``). The produced graph is
    identical to :func:`build_graph`: only the per-file read+parse is skipped when the current
    content signature matches the one the cached extract was produced from, while the whole-project
    assembly always runs. A change to the Veridge version, parser availability, or extractor
    fingerprint invalidates the cache, forcing a full rebuild.
    """
    root_p = Path(root).resolve()
    if not root_p.is_dir():
        raise NotADirectoryError(f"not a directory: {root_p}")
    rels = _rels if _rels is not None else iter_files(root_p)
    extracts, read_sigs = _extract_all(
        root_p, rels, signatures=signatures, prev=_load_prev_extracts(root_p))
    g = _assemble(root_p, rels, extracts, project, sessions)
    _save_extracts(root_p, extracts, read_sigs)
    return g


def _describe(g: Graph) -> None:
    for node in g.nodes.values():
        if node.kind is Kind.AREA:
            node.description = f"area '{node.label}'"
            continue
        inbound = len(g.in_edges(node.id))
        if node.kind is Kind.SYMBOL:
            node.description = f"{node.meta.get('symbol', 'symbol')} in {node.path}"
        elif node.kind is Kind.FILE:
            cat = node.category.value if node.category else "file"
            area = _top_area(node.path) if node.path else AREA_ROOT
            where = "root" if area == AREA_ROOT else f"area '{area}'"
            tail = f" · {inbound} inbound" if inbound else ""
            node.description = f"{cat} · {where}{tail}"
        elif node.kind is Kind.DECISION:
            node.description = f"decision · {inbound} mentions"
