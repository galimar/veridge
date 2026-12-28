"""The incremental build must be identical to a full build, always.

`build_cached` reuses cached per-file extracts for files whose freshness signature is unchanged;
`build_graph` reads everything. The graph they produce must be byte-identical after any mutation
(modify / add / remove / rename), and a Veridge/parser version change must discard the cache.
"""
from __future__ import annotations

import json
import os

from veridge import store
from veridge.freshness import build_manifest
from veridge.indexer import build_cached, build_graph


def _digest(g):
    nodes = sorted(
        (n.id, n.kind.value, n.description or "",
         json.dumps(n.meta, sort_keys=True, ensure_ascii=False))
        for n in g.nodes.values())
    edges = sorted((e.source, e.type.value, e.target) for e in g.edges)
    return nodes, edges


def _full(root):
    return _digest(build_graph(root, sessions=False))


def _incremental(root):
    sigs = build_manifest(root)                     # current signatures (the manifest)
    return _digest(build_cached(root, signatures=sigs, sessions=False))


def _seed(tmp_path):
    def w(rel, text):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    w("a.py", "import b\n\n\ndef f():\n    return g()\n")
    w("b.py", "def g():\n    return 1\n")
    w("pkg/__init__.py", "")
    w("pkg/util.py", "def helper():\n    return 0\n")
    w("docs/README.md", "See [util](pkg/util.py) and decision ADR-7.\n")
    w("web/app.ts", "import { x } from './util'\nexport function run() { return x + g() }\n")
    w("web/util.ts", "export const x = 1\n")
    return w


def test_incremental_matches_full_across_mutations(tmp_path):
    w = _seed(tmp_path)

    assert _incremental(tmp_path) == _full(tmp_path)          # cold cache == full

    w("b.py", "def g():\n    return 2\n\n\ndef h():\n    return g()\n")   # modify
    assert _incremental(tmp_path) == _full(tmp_path)

    w("c.py", "from a import f\n\n\ndef uses():\n    return f()\n")       # add
    assert _incremental(tmp_path) == _full(tmp_path)

    (tmp_path / "b.py").unlink()                                          # remove
    assert _incremental(tmp_path) == _full(tmp_path)

    (tmp_path / "a.py").rename(tmp_path / "a2.py")                        # rename
    assert _incremental(tmp_path) == _full(tmp_path)

    w("docs/README.md", "Now links [app](web/app.ts); ADR-7 and RFC-3.\n")  # doc refs change
    assert _incremental(tmp_path) == _full(tmp_path)


def test_stale_cache_version_is_discarded(tmp_path):
    _seed(tmp_path)
    _incremental(tmp_path)                           # writes cache.json
    cache = store.load_cache(tmp_path)
    assert cache and cache.get("files")              # cache really was written
    cache["veridge"] = "0.0.0-not-this-version"      # simulate a version bump
    store.save_cache(tmp_path, cache)
    # the stale-version cache must be ignored -> still identical to a full build
    assert _incremental(tmp_path) == _full(tmp_path)


def test_corrupt_cache_entry_falls_back_to_reextract(tmp_path):
    _seed(tmp_path)
    _incremental(tmp_path)
    cache = store.load_cache(tmp_path)
    some_file = next(iter(cache["files"]))
    cache["files"][some_file]["extract"] = {"garbage": True}   # unreadable entry
    store.save_cache(tmp_path, cache)
    assert _incremental(tmp_path) == _full(tmp_path)           # re-extracts that file, no crash


def test_extractor_fingerprint_change_discards_cache(tmp_path):
    _seed(tmp_path)
    _incremental(tmp_path)
    cache = store.load_cache(tmp_path)
    cache["fingerprint"] = "stale-extractor-fingerprint"       # simulate an extractor/parser change
    store.save_cache(tmp_path, cache)
    assert _incremental(tmp_path) == _full(tmp_path)           # cache ignored -> full rebuild


def test_large_parsed_file_change_is_not_missed(tmp_path):
    """A >1MB parsed file must still re-extract on a content change — even one that preserves size
    and mtime — because it now carries a content signature, not a stat one."""
    big = tmp_path / "big.py"
    pad = "# pad line to grow the file\n" * 60_000          # ~1.6MB, same length regardless of a/b
    big.write_text(f"def a():\n    return 1\n{pad}", encoding="utf-8")
    assert big.stat().st_size > store.MAX_FILE_BYTES // 5     # comfortably over the 1MB old cap
    before = big.stat()

    assert _incremental(tmp_path) == _full(tmp_path)          # cold

    size_before = big.stat().st_size
    big.write_text(f"def b():\n    return 1\n{pad}", encoding="utf-8")   # same length, new symbol
    assert big.stat().st_size == size_before
    os.utime(big, ns=(before.st_atime_ns, before.st_mtime_ns))          # restore mtime (worst case)
    assert _incremental(tmp_path) == _full(tmp_path)          # still re-extracted: symbol b, not a


def test_cached_signatures_are_content_based(tmp_path):
    """Every stored (sig, extract) pair is keyed on the content of the bytes it came from."""
    _seed(tmp_path)
    _incremental(tmp_path)
    cache = store.load_cache(tmp_path)
    for rel, entry in cache["files"].items():
        expected = store.content_signature((tmp_path / rel).read_bytes())
        assert entry["sig"] == expected                       # sig matches the file's actual bytes


def test_lone_cr_line_endings_match_full_build(tmp_path):
    """A lone-CR line-ending flip (same content) must not reuse a stale extract: the parsed bytes
    are newline-normalised like the signature, so incremental stays identical to a full build."""
    f = tmp_path / "m.ts"
    f.write_text("export function a() { return 1 }\n"
                 "export function b() { return a() }\n", encoding="utf-8")
    assert _incremental(tmp_path) == _full(tmp_path)          # cold (LF)
    f.write_bytes(f.read_bytes().replace(b"\n", b"\r"))       # rewrite with lone-CR endings
    assert _incremental(tmp_path) == _full(tmp_path)          # CR flip still equals a full build


def test_malformed_files_container_does_not_crash(tmp_path):
    """A cache whose metadata matches but whose `files` is not a mapping degrades to full build."""
    _seed(tmp_path)
    _incremental(tmp_path)
    cache = store.load_cache(tmp_path)
    cache["files"] = ["not", "a", "dict"]                     # valid JSON, wrong shape
    store.save_cache(tmp_path, cache)
    assert _incremental(tmp_path) == _full(tmp_path)          # no crash, full rebuild
