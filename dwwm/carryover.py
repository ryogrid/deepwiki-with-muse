"""Carry generated pages over a re-plan.

A re-plan replaces the whole page tree, and page identity (id, file name) is
the dotted number — so inserting one section renumbers every later page.
Instead of regenerating them all, match each new page to its old
counterpart (number-stripped path, then title under a matched parent), move
the existing file, keep it 'done', rewrite inter-page links for the moves,
and delete the files of old pages that no longer exist."""

import os
import re
import shutil
import sqlite3
from pathlib import Path

from . import db as dbm

_NUM_PREFIX = re.compile(r"^\d+(?:\.\d+)*-")
_LINK = re.compile(r"(\[[^\]]*\]\()([^)\s]+)((?:\s[^)]*)?\))")
# Spans whose links are never wiki-page links: the <details> source block
# (repo links) and fenced code blocks.
_PROTECTED = re.compile(r"<details>.*?</details>|^```.*?^```",
                        re.DOTALL | re.MULTILINE)
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")

MAX_PROMPT_PAGES = 300
MAX_PROMPT_SOURCES = 3
MAX_PROMPT_BYTES = 20 * 1024


def snapshot(db: sqlite3.Connection) -> dict:
    """Old page tree + recorded sources, taken before apply_structure."""
    pages = dbm.all_pages(db)
    return {"pages": pages,
            "sources": {p["id"]: dbm.page_sources(db, p["id"])
                        for p in pages}}


def describe(snap: dict) -> str:
    """Bounded listing of the existing tree for the planning prompt."""
    pages = sorted(snap["pages"], key=lambda p: _numkey(p["id"]))
    if not pages:
        return "(none — fresh wiki)"
    lines = []
    for p in pages[:MAX_PROMPT_PAGES]:
        srcs = snap["sources"].get(p["id"], [])
        shown = ", ".join(srcs[:MAX_PROMPT_SOURCES])
        if len(srcs) > MAX_PROMPT_SOURCES:
            shown += f", … (+{len(srcs) - MAX_PROMPT_SOURCES})"
        lines.append(
            f"- id `{p['id']}` [{p['kind']}] \"{p['title']}\" — "
            f"file `{p['file']}` — parent: {p['parent'] or 'none'}"
            + (f" — sources: {shown}" if shown else ""))
    if len(pages) > MAX_PROMPT_PAGES:
        lines.append(f"- … ({len(pages) - MAX_PROMPT_PAGES} more pages)")
    text = "\n".join(lines)
    if len(text) > MAX_PROMPT_BYTES:
        text = text[:MAX_PROMPT_BYTES].rsplit("\n", 1)[0] + "\n- … (truncated)"
    return text


def _numkey(pid: str):
    return [int(x) for x in str(pid).split(".")]


def norm_path(f: str) -> str:
    """`13-Heap/13.2-Tuple-Codec.md` -> `Heap/Tuple-Codec.md`."""
    return "/".join(_NUM_PREFIX.sub("", c) for c in Path(f).parts)


def norm_title(t: str) -> str:
    # Unicode-aware: a Japanese title must not normalize to "" (and so
    # match every other non-ASCII title).
    return "".join(ch for ch in t.lower() if ch.isalnum())


def match_pages(old: list[dict], new: list[dict]) -> dict[str, str]:
    """new id -> old id, one-to-one."""
    pairs: dict[str, str] = {}
    used: set[str] = set()

    # Primary: number-stripped file path. Ambiguous keys are skipped.
    def by_key(pages, key):
        out: dict[str, list[dict]] = {}
        for p in pages:
            out.setdefault(key(p), []).append(p)
        return {k: v[0] for k, v in out.items() if len(v) == 1}

    old_by_path = by_key(old, lambda p: norm_path(p["file"]))
    new_by_path = by_key(new, lambda p: norm_path(p["file"]))
    for k, np_ in new_by_path.items():
        op = old_by_path.get(k)
        if op:
            pairs[np_["id"]] = op["id"]
            used.add(op["id"])

    # Fallback: same title and matched parents (or both top-level).
    # Parents first so a fallback match can anchor its children.
    for np_ in sorted(new, key=lambda p: str(p["id"]).count(".")):
        if np_["id"] in pairs:
            continue
        want_parent = pairs.get(np_["parent"]) if np_["parent"] else None
        if np_["parent"] and want_parent is None:
            continue
        if not norm_title(np_["title"]):
            continue
        cands = [op for op in old if op["id"] not in used
                 and norm_title(op["title"]) == norm_title(np_["title"])
                 and op["parent"] == want_parent]
        if len(cands) == 1:
            pairs[np_["id"]] = cands[0]["id"]
            used.add(cands[0]["id"])
    return pairs


def _safe(out_dir: Path, f: str) -> Path | None:
    """Resolved page path inside OUT, never README.md or .dwwm/."""
    p = (out_dir / f).resolve()
    if not p.is_relative_to(out_dir) or p == out_dir / "README.md" \
            or dbm.STATE_DIR in p.relative_to(out_dir).parts:
        return None
    return p


def _rewrite_links(text: str, old_dir: str, new_dir: str,
                   moves: dict[str, str], removed: set[str]
                   ) -> tuple[str, bool]:
    """Rewrite relative links outside <details>/code fences for file moves.
    Returns (text, links_to_removed_page)."""
    hit_removed = False

    def fix(m: re.Match) -> str:
        nonlocal hit_removed
        target = m.group(2)
        path, sep, anchor = target.partition("#")
        if not path or path.startswith("/") or _SCHEME.match(path):
            return m.group(0)
        resolved = os.path.normpath(os.path.join(old_dir, path))
        if resolved in removed:
            hit_removed = True
            return m.group(0)
        dest = moves.get(resolved, resolved)
        if dest == resolved and old_dir == new_dir:
            return m.group(0)
        rel = os.path.relpath(dest, new_dir)
        if rel == os.path.normpath(path):
            return m.group(0)  # unchanged — keep the original spelling
        return m.group(1) + rel + sep + anchor + m.group(3)

    out, pos = [], 0
    for pm in _PROTECTED.finditer(text):
        out.append(_LINK.sub(fix, text[pos:pm.start()]))
        out.append(pm.group(0))
        pos = pm.end()
    out.append(_LINK.sub(fix, text[pos:]))
    return "".join(out), hit_removed


def carry_over(db: sqlite3.Connection, out_dir: str | Path,
               snap: dict) -> dict:
    """Apply carry-over after apply_structure replaced the tree with `snap`
    as the previous one. Returns a summary."""
    out_dir = Path(out_dir).resolve()
    old = snap["pages"]
    new = dbm.all_pages(db)
    summary = {"carried": [], "moved": [], "removed": [], "new": [],
               "regen": [], "relinked": [], "stale_links": []}
    if not old:
        summary["new"] = [p["id"] for p in new]
        return summary

    pairs = match_pages(old, new)
    old_by_id = {p["id"]: p for p in old}
    matched_old = set(pairs.values())

    # Old files that exist on disk, by OUT-relative path.
    def on_disk(f: str) -> bool:
        p = _safe(out_dir, f)
        return p is not None and p.is_file()

    moves: dict[str, str] = {}       # old rel path -> new rel path
    kept: set[str] = set()           # new ids carried as 'done'
    page_old_file: dict[str, str] = {}  # new id -> where its file was
    for np_ in new:
        op = old_by_id.get(pairs.get(np_["id"], ""))
        if op is None:
            summary["new"].append(np_["id"])
            continue
        if not on_disk(op["file"]) or _safe(out_dir, np_["file"]) is None:
            summary["regen"].append(np_["id"])
            continue
        page_old_file[np_["id"]] = op["file"]
        # The file moves with the page: so does the language it is in.
        db.execute("UPDATE pages SET lang=? WHERE id=?",
                   (op.get("lang"), np_["id"]))
        if op["file"] != np_["file"]:
            moves[os.path.normpath(op["file"])] = os.path.normpath(np_["file"])
        if op["status"] == "done" and op["kind"] == np_["kind"]:
            db.execute("UPDATE pages SET status='done', attempts=0 "
                       "WHERE id=?", (np_["id"],))
            # The old recorded sources are what the page really documents.
            db.execute("DELETE FROM page_sources WHERE page_id=?",
                       (np_["id"],))
            for s in snap["sources"].get(op["id"], []):
                db.execute("INSERT OR IGNORE INTO page_sources(page_id,src) "
                           "VALUES(?,?)", (np_["id"], s))
            kept.add(np_["id"])
        else:
            summary["regen"].append(np_["id"])

    # Old pages with no counterpart: their files go (planned files only).
    # A path some new page reuses is left for that page to overwrite.
    new_files = {os.path.normpath(p["file"]) for p in new}
    removed: set[str] = set()
    for op in old:
        f = os.path.normpath(op["file"])
        if op["id"] in matched_old or f in new_files:
            continue
        removed.add(f)
        summary["removed"].append(op["file"])

    # Two-phase move via a scratch dir so chained/swapped paths can't clobber
    # each other; stale files are deleted in between.
    tmp = out_dir / dbm.STATE_DIR / "carry-tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    staged = []
    for i, (src, dst) in enumerate(sorted(moves.items())):
        t = tmp / f"{i}.md"
        os.replace(_safe(out_dir, src), t)
        staged.append((t, dst))
    dirs: set[Path] = set()
    for f in removed:
        p = _safe(out_dir, f)
        if p is not None and p.is_file():
            p.unlink()
        if p is not None:
            dirs.add(p.parent)
    for src in moves:
        dirs.add(_safe(out_dir, src).parent)
    for t, dst in staged:
        d = _safe(out_dir, dst)
        d.parent.mkdir(parents=True, exist_ok=True)
        os.replace(t, d)
    shutil.rmtree(tmp, ignore_errors=True)
    # Drop directories the moves/removals left empty (up to OUT).
    for d in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
        while d != out_dir and d.is_relative_to(out_dir) \
                and dbm.STATE_DIR not in d.relative_to(out_dir).parts:
            try:
                d.rmdir()
            except OSError:
                break
            d = d.parent

    # Fix inter-page links in every planned page on disk.
    for np_ in new:
        p = _safe(out_dir, np_["file"])
        if p is None or not p.is_file():
            continue
        old_f = page_old_file.get(np_["id"], np_["file"])
        text = p.read_text(errors="replace")
        fixed, stale = _rewrite_links(
            text, os.path.dirname(os.path.normpath(old_f)),
            os.path.dirname(os.path.normpath(np_["file"])), moves, removed)
        if fixed != text:
            p.write_text(fixed)
            summary["relinked"].append(np_["id"])
        if stale:
            # Linked to a page that no longer exists — regenerate it.
            db.execute("UPDATE pages SET status='pending', attempts=0 "
                       "WHERE id=?", (np_["id"],))
            if np_["id"] in kept:
                kept.discard(np_["id"])
                summary["regen"].append(np_["id"])
            summary["stale_links"].append(np_["id"])
    db.commit()
    for np_ in new:
        if np_["id"] in kept:
            old_f = page_old_file[np_["id"]]
            if old_f == np_["file"]:
                summary["carried"].append(np_["id"])
            else:
                summary["moved"].append(f"{old_f} -> {np_['file']}")
    return summary


def format_summary(s: dict) -> str:
    lines = [f"carry-over: {len(s['carried'])} carried, "
             f"{len(s['moved'])} moved, {len(s['removed'])} removed, "
             f"{len(s['new'])} new, {len(s['regen'])} to regenerate"]
    for m in s["moved"]:
        lines.append(f"  moved   {m}")
    for r in s["removed"]:
        lines.append(f"  removed {r}")
    if s["stale_links"]:
        lines.append("  linked to removed pages (regenerating): "
                     + ", ".join(s["stale_links"]))
    return "\n".join(lines)
