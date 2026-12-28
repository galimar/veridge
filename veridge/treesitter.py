"""Optional multi-language symbol parsing via tree-sitter.

The core parses Python with the stdlib ``ast`` (zero dependencies). This module adds
symbol-level extraction — functions/classes and a within-file call graph — for JavaScript,
TypeScript, Go, Rust, Java, PHP and Vue SFCs (the ``<script>`` block parsed as JS/TS), **only**
when the optional ``[treesitter]`` extra is installed.
Everything degrades gracefully: with the extra absent, :func:`extract_symbols` returns ``None``
and the indexer falls back to file-level information for those languages.

tree-sitter's Python bindings have shipped two shapes over time — one where node fields are
*properties* (``node.type``, ``node.children``) and one where they are *methods*
(``node.kind()``, ``node.child(i)``). The small accessors below tolerate both, so the extra
keeps working across binding versions. The output (:class:`Symbol`) matches
:mod:`veridge.parse_python`, so the indexer treats every language through one code path.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import cache, lru_cache

LANG_BY_EXT: dict[str, str] = {
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".tsx": "tsx",
    ".go": "go", ".rs": "rust", ".java": "java", ".php": "php",
}

# `.vue` isn't a tree-sitter grammar here; its <script> block is parsed as JS/TS instead.
SYMBOL_EXTS = frozenset(LANG_BY_EXT) | {".vue"}

_VUE_SCRIPT = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.IGNORECASE | re.DOTALL)
_VUE_TS = re.compile(r"""lang\s*=\s*['"]?(ts|typescript|tsx)""", re.IGNORECASE)

_DEF_KINDS: dict[str, dict[str, str]] = {
    "javascript": {
        "function_declaration": "function", "generator_function_declaration": "function",
        "class_declaration": "class", "method_definition": "function",
    },
    "typescript": {
        "function_declaration": "function", "generator_function_declaration": "function",
        "class_declaration": "class", "abstract_class_declaration": "class",
        "interface_declaration": "class", "method_definition": "function",
    },
    "go": {"function_declaration": "function", "method_declaration": "function"},
    "rust": {
        "function_item": "function", "struct_item": "class",
        "enum_item": "class", "trait_item": "class",
    },
    "java": {
        "class_declaration": "class", "interface_declaration": "class",
        "enum_declaration": "class", "method_declaration": "function",
        "constructor_declaration": "function",
    },
    "php": {
        "function_definition": "function", "method_declaration": "function",
        "class_declaration": "class", "interface_declaration": "class",
        "trait_declaration": "class", "enum_declaration": "class",
    },
}
_DEF_KINDS["tsx"] = _DEF_KINDS["typescript"]

_CALL_TYPES: dict[str, dict[str, str]] = {
    "javascript": {"call_expression": "function"},
    "typescript": {"call_expression": "function"},
    "tsx": {"call_expression": "function"},
    "go": {"call_expression": "function"},
    "rust": {"call_expression": "function", "macro_invocation": "macro"},
    "java": {"method_invocation": "name"},
    "php": {
        "function_call_expression": "function", "member_call_expression": "name",
        "scoped_call_expression": "name", "nullsafe_member_call_expression": "name",
    },
}

# PHP names its identifier leaves ``name`` (others use ``identifier`` etc.); harmless elsewhere.
_IDENT_TYPES = frozenset({
    "identifier", "property_identifier", "field_identifier", "type_identifier", "name",
})


@dataclass
class Symbol:
    name: str
    qualname: str
    kind: str
    lineno: int
    calls: list[str] = field(default_factory=list)


@lru_cache(maxsize=1)
def available() -> bool:
    """True if the optional tree-sitter extra is importable."""
    try:
        import tree_sitter_language_pack  # noqa: F401
        return True
    except Exception:
        return False


@cache
def _parser(lang: str):
    from tree_sitter_language_pack import get_parser
    return get_parser(lang)


# -- binding-shape-tolerant accessors (property vs method) ------------------
def _resolve(obj, name: str):
    v = getattr(obj, name, None)
    return v() if callable(v) else v


def _root(tree):
    r = tree.root_node
    return r() if callable(r) else r


class _Access:
    """Node accessors bound **once** to the parser's binding shape (node fields as properties
    vs methods), so the hot tree walk skips the per-node getattr/callable probing. A binding is
    consistent within one tree, so detecting the shape from the root is safe for every node.
    """

    __slots__ = ("_type_prop", "_kind_method", "_children_prop", "_count_method")

    def __init__(self, root) -> None:
        self._type_prop = isinstance(getattr(root, "type", None), str)
        self._kind_method = callable(getattr(root, "kind", None))
        self._children_prop = isinstance(getattr(root, "children", None), (list, tuple))
        self._count_method = callable(getattr(root, "child_count", None))

    def ntype(self, node) -> str | None:
        if self._type_prop:
            t = node.type
            return t if isinstance(t, str) else None
        k = node.kind() if self._kind_method else node.kind
        return k if isinstance(k, str) else None

    def children(self, node) -> list:
        if self._children_prop:
            return node.children
        cnt = (node.child_count() if self._count_method else node.child_count) or 0
        return [node.child(i) for i in range(cnt)]


def _field_child(node, field_name: str):
    f = getattr(node, "child_by_field_name", None)
    if f is None:
        return None
    try:
        return f(field_name)
    except Exception:
        return None


def _line(node) -> int:
    for attr in ("start_point", "start_position"):
        p = getattr(node, attr, None)
        if p is None:
            continue
        p = p() if callable(p) else p
        row = getattr(p, "row", None)
        if row is None and hasattr(p, "__getitem__"):
            row = p[0]
        if row is not None:
            return int(row) + 1
    return 1


def _text(node, data: bytes) -> str:
    sb, eb = _resolve(node, "start_byte"), _resolve(node, "end_byte")
    return data[sb:eb].decode("utf-8", "ignore")


def _name_of(node, data: bytes) -> str | None:
    nm = _field_child(node, "name")
    return _text(nm, data) if nm is not None else None


def _last_ident(node, data: bytes, acc: _Access) -> str | None:
    """The last identifier-like leaf under ``node`` (the bare callee name of a call)."""
    order: list = []

    def collect(n):
        ch = acc.children(n)                     # fetch children once, not twice
        if not ch and acc.ntype(n) in _IDENT_TYPES:
            order.append(n)
        for c in ch:
            collect(c)

    collect(node)
    return _text(order[-1], data) if order else None


def _callee_name(node, data: bytes, field_name: str, acc: _Access) -> str | None:
    return _last_ident(_field_child(node, field_name) or node, data, acc)


def _walk(node, lang: str, data: bytes, stack: list[Symbol], out: list[Symbol],
          acc: _Access) -> None:
    defs = _DEF_KINDS[lang]
    calls = _CALL_TYPES[lang]
    t = acc.ntype(node)
    pushed = False
    if t in defs:
        name = _name_of(node, data)
        if name:
            qual = f"{stack[-1].qualname}.{name}" if stack else name
            sym = Symbol(name, qual, defs[t], _line(node), [])
            out.append(sym)
            stack.append(sym)
            pushed = True
    elif t in calls and stack:
        callee = _callee_name(node, data, calls[t], acc)
        if callee and callee not in stack[-1].calls:
            stack[-1].calls.append(callee)
    for ch in acc.children(node):
        _walk(ch, lang, data, stack, out, acc)
    if pushed:
        stack.pop()


def _symbols_for_lang(lang: str, source: str) -> list[Symbol] | None:
    """Parse ``source`` with grammar ``lang`` and return its symbols (``None`` on failure)."""
    try:
        parser = _parser(lang)
        data = source.encode("utf-8", "ignore")
        try:
            tree = parser.parse(source)          # method-style bindings want str
        except TypeError:
            tree = parser.parse(data)            # property-style bindings want bytes
        root = _root(tree)
        out: list[Symbol] = []
        _walk(root, lang, data, [], out, _Access(root))
        return out
    except Exception:
        return None


def _vue_symbols(source: str) -> list[Symbol]:
    """Symbols from a Vue SFC: parse each ``<script>`` block as JS/TS, offsetting line numbers."""
    out: list[Symbol] = []
    for m in _VUE_SCRIPT.finditer(source):
        lang = "typescript" if _VUE_TS.search(m.group(1)) else "javascript"
        offset = source.count("\n", 0, m.start(2))   # lines before the script body
        for s in _symbols_for_lang(lang, m.group(2)) or ():
            s.lineno += offset
            out.append(s)
    return out


def extract_symbols(ext: str, source: str) -> list[Symbol] | None:
    """Return the symbols defined in ``source`` for the language of ``ext``.

    ``None`` means "not handled here" — the extra is missing, the language is unsupported, or
    parsing failed — so the caller falls back cleanly. ``.vue`` files are handled by parsing
    their ``<script>`` block(s) as JavaScript/TypeScript.
    """
    if not available():
        return None
    if ext == ".vue":
        return _vue_symbols(source)
    lang = LANG_BY_EXT.get(ext)
    return _symbols_for_lang(lang, source) if lang else None
