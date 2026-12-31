"""Incremental update: regenerate only the pages a change actually touches.

The page set for one `update` is exactly:

  (a) metadata  — pages whose page_sources include a changed/added/deleted
                  file (no parent propagation),
  (b) agent     — pages a triage agent call judges related to the change
                  (Go reverse-dep candidates are only *hints* for it),
  (c) new       — pages the triage agent creates for new, uncovered code,
                  appended with the next free id (nothing is renumbered),

plus the bookkeeping that keeps links valid (parents of new pages, pages
linking to removed pages) and every page left non-'done' by an earlier,
interrupted run. A change never triggers a re-plan; only `--full` does.

Change detection diffs the `files` table before vs after `indexer.scan`,
so the scan's exclude rules (saved --exclude dirs, DEFAULT_EXCLUDE_DIRS,
OUT, .dwwm) apply automatically. The git diff
since `last_generated_sha`, when usable, only supplements it (files above
indexer.HASH_LIMIT carry no content hash, and a standalone `scan` may have
refreshed `files` already)."""

import json
import os
import re
import sqlite3
from pathlib import Path

from . import db as dbm, gitutil, indexer, planner, scope, tasks

# Languages whose files never create new pages on their own (they can still
# dirty pages that list them as sources).
NON_CODE_LANGS = ("markdown", "json", "yaml", "toml", "other")

# Bounds for the triage prompt.
MAX_LIST_FILES = 300
MAX_CATALOG_PAGES = 400
MAX_CATALOG_SOURCES = 8

LEFTOVER_REASON = ("left pending by an earlier interrupted or failed run — "
                   "refresh it against the current code")


# --- change detection ---------------------------------------------------------

def _files_snapshot(db: sqlite3.Connection) -> dict[str, tuple]:
    return {r[0]: (r[1], r[2], r[3]) for r in
            db.execute("SELECT path, sha256, bytes, lang FROM files")}


def _out_rel(db: sqlite3.Connection, repo: Path,
             out_dir: Path | None) -> Path | None:
    """OUT relative to the repo (real repo_root first: `repo` may be a pinned
    worktree, which never contains OUT; the relative layout is identical)."""
    if out_dir is None:
        return None
    for base in (dbm.get_state(db, "repo_root"), repo):
        if not base:
            continue
        try:
            return Path(out_dir).resolve().relative_to(Path(base).resolve())
        except ValueError:
            continue
    return None


def detect_changes(db: sqlite3.Connection, repo: str | Path,
                   before: dict[str, tuple], after: dict[str, tuple],
                   out_dir: str | Path | None = None,
                   trust_index: bool = True) -> dict:
    """Return {'changed', 'added', 'deleted'} (sorted path lists).

    Primary signal: the `files` table before vs after the rescan. A file
    over HASH_LIMIT is hashed as 'bigfile', so it counts as changed when its
    size changed — or when git reports it modified since the baseline.
    With `trust_index` False (the `files` table was refreshed by a
    standalone `scan` since the last capture), every git-reported path that
    survives the exclude rules counts, hash-equal or not.
    """
    repo = Path(repo)
    changed = {p for p in set(before) & set(after)
               if before[p][:2] != after[p][:2]}
    added = set(after) - set(before)
    deleted = set(before) - set(after)

    last = dbm.get_state(db, "last_generated_sha")
    diff = (gitutil.changed_files(repo, last)
            if last and gitutil.is_ancestor(repo, last) else None)
    if diff:
        extra = set(json.loads(dbm.get_state(db, "excludes") or "[]"))
        out_rel = _out_rel(db, repo, out_dir)
        covered = {r[0] for r in db.execute("SELECT src FROM page_sources")}
        for p in set(diff["modified"]) | set(diff["added"]) \
                | set(diff["deleted"]):
            if indexer.is_excluded(Path(p), out_rel, extra):
                continue
            if p in after:
                # Hash-equal files are genuinely unchanged — only trust git
                # where the hash carries no information.
                if after[p][0] == "bigfile" or not trust_index:
                    (changed if p in before else added).add(p)
            elif p in before or p in covered:
                deleted.add(p)
    # Test files are excluded by the scan, so an index built before that
    # rule would otherwise report every one of them as deleted.
    # The same goes for files outside the source scope after it narrowed.
    includes = scope.saved(db)
    skip = {p for p in changed | added | deleted
            if indexer.is_test_file(p) or not scope.contains(p, includes)}
    changed, added, deleted = changed - skip, added - skip, deleted - skip
    return {"changed": sorted(changed - added), "added": sorted(added),
            "deleted": sorted(deleted - set(after))}


def _merge_changes(pending: dict | None, new: dict,
                   after: dict[str, tuple], includes=()) -> dict:
    """Union a persisted (not yet materialized) change set with the new one,
    re-classifying each path against the current index. Paths outside the
    source scope `includes` are dropped."""
    allp: dict[str, str] = {}
    for src in (pending or {}), new:
        for kind in ("changed", "added", "deleted"):
            for p in src.get(kind, []):
                if indexer.is_test_file(p) \
                        or not scope.contains(p, includes):
                    continue
                # 'added' wins over 'changed' (still new to the wiki).
                if allp.get(p) != "added":
                    allp[p] = kind
    out = {"changed": [], "added": [], "deleted": []}
    for p, kind in sorted(allp.items()):
        if p not in after:
            kind = "deleted"
        elif kind == "deleted":
            kind = "changed"
        out[kind].append(p)
    return out


def _changes_empty(c: dict | None) -> bool:
    return not c or not (c.get("changed") or c.get("added")
                         or c.get("deleted"))


# --- page selection -------------------------------------------------------------

def metadata_pages(db: sqlite3.Connection, files: set[str]) -> dict:
    """(a): page_id -> sorted list of matching changed files. No parents."""
    hit: dict[str, set[str]] = {}
    for pid, src in db.execute("SELECT page_id, src FROM page_sources"):
        if src in files:
            hit.setdefault(pid, set()).add(src)
    known = {r[0] for r in db.execute("SELECT id FROM pages")}
    return {p: sorted(s) for p, s in hit.items() if p in known}


def compute_dirty(db: sqlite3.Connection, changes: dict,
                  dep_depth: int = 1) -> dict:
    """Map a change set to the metadata page set plus triage inputs.

    Returns {'pages': {pid: [files]}, 'candidates': {pid: [files]},
    'uncovered': [...]}: `candidates` are pages reached only through Go
    reverse deps (hints for the triage agent, never auto-dirtied);
    `uncovered` are changed/added code files no page lists as a source.
    """
    touched = set(changes["changed"]) | set(changes["added"]) \
        | set(changes["deleted"])
    pages = metadata_pages(db, touched)
    candidates: dict = {}
    if dep_depth > 0 and touched:
        rdeps = indexer.reverse_deps(db, touched, dep_depth)
        candidates = {p: f for p, f in metadata_pages(db, rdeps).items()
                      if p not in pages}
    covered = {r[0] for r in db.execute("SELECT src FROM page_sources")}
    code = {r[0] for r in db.execute(
        "SELECT path FROM files WHERE lang NOT IN (%s)"
        % ",".join("?" * len(NON_CODE_LANGS)), NON_CODE_LANGS)}
    uncovered = sorted((set(changes["changed"]) | set(changes["added"]))
                       & code - covered)
    return {"pages": pages, "candidates": candidates, "uncovered": uncovered}


# --- triage agent -----------------------------------------------------------------

def _bullets(items, limit=MAX_LIST_FILES) -> str:
    items = list(items)
    lines = [f"- `{x}`" for x in items[:limit]]
    if len(items) > limit:
        lines.append(f"- … ({len(items) - limit} more)")
    return "\n".join(lines) or "(none)"


def _page_map_text(db, m: dict) -> str:
    if not m:
        return "(none)"
    titles = {r[0]: r[1] for r in db.execute("SELECT id, title FROM pages")}
    return "\n".join(
        f"- {pid} \"{titles.get(pid, '?')}\" — "
        + ", ".join(f"`{f}`" for f in files[:MAX_CATALOG_SOURCES])
        + (" …" if len(files) > MAX_CATALOG_SOURCES else "")
        for pid, files in sorted(m.items(), key=lambda kv: _numkey(kv[0])))


def _catalog(db) -> str:
    rows = sorted(db.execute(
        "SELECT id, title, file, kind, parent FROM pages").fetchall(),
        key=lambda r: _numkey(r[0]))
    lines = []
    for pid, title, f, kind, parent in rows[:MAX_CATALOG_PAGES]:
        srcs = dbm.page_sources(db, pid)
        s = ", ".join(srcs[:MAX_CATALOG_SOURCES])
        if len(srcs) > MAX_CATALOG_SOURCES:
            s += f", … (+{len(srcs) - MAX_CATALOG_SOURCES})"
        lines.append(f"- {pid} | {title} | {f} | {kind} | "
                     f"parent={parent or '-'} | {s or '-'}")
    if len(rows) > MAX_CATALOG_PAGES:
        lines.append(f"- … ({len(rows) - MAX_CATALOG_PAGES} more pages)")
    return "\n".join(lines) or "(no pages)"


def _numkey(pid: str):
    try:
        return [int(x) for x in str(pid).split(".")]
    except ValueError:
        return [0]


def validate_triage(db: sqlite3.Connection, obj, changes: dict,
                    selected: set[str]) -> tuple[dict, list[str], list[str]]:
    """Strictly validate the triage JSON. Returns (plan, errors, warnings).

    Errors (bad shape) trigger the retry; warnings are entries dropped
    individually (unknown ids, unindexed sources, …)."""
    plan = {"related": [], "assign": [], "new_pages": [], "remove": []}
    if not isinstance(obj, dict):
        return plan, ["top level must be a JSON object"], []
    errs: list[str] = []
    warns: list[str] = []
    for k in plan:
        v = obj.get(k, [])
        if not isinstance(v, list):
            errs.append(f"'{k}' must be a list")
        elif any(not isinstance(e, dict) for e in v):
            errs.append(f"every '{k}' entry must be an object")
    if errs:
        return plan, errs, warns

    pages = {r[0]: r for r in db.execute(
        "SELECT id, title, file, parent, kind FROM pages")}
    indexed = {r[0]: r[1] for r in db.execute("SELECT path, lang FROM files")}
    deleted = set(changes["deleted"])

    for e in obj.get("related", []):
        pid = str(e.get("id", ""))
        if pid not in pages:
            warns.append(f"related: unknown page id {pid!r} dropped")
        elif pid not in selected:
            plan["related"].append(
                {"id": pid, "reason": str(e.get("reason") or
                                          "related to the change")})

    for e in obj.get("assign", []):
        f, pid = str(e.get("file", "")), str(e.get("page", ""))
        if pid not in pages:
            warns.append(f"assign: unknown page id {pid!r} dropped")
        elif f not in indexed:
            warns.append(f"assign: {f!r} is not an indexed file, dropped")
        else:
            plan["assign"].append({"file": f, "page": pid})

    for i, e in enumerate(obj.get("new_pages", [])):
        parent = e.get("parent")
        parent = str(parent) if parent not in (None, "", "null") else None
        title = str(e.get("title") or "").strip()
        kind = e.get("kind", "leaf")
        srcs = e.get("sources")
        if not title:
            warns.append(f"new_pages[{i}]: missing title, dropped")
            continue
        if kind not in ("leaf", "section"):
            warns.append(f"new_pages[{i}]: bad kind {kind!r}, dropped")
            continue
        if parent is not None and parent not in pages:
            warns.append(f"new_pages[{i}]: unknown parent {parent!r}, "
                         "dropped")
            continue
        if parent is not None and parent.count(".") >= planner.MAX_DEPTH - 1:
            warns.append(f"new_pages[{i}]: parent {parent!r} too deep "
                         f"(max depth {planner.MAX_DEPTH}), dropped")
            continue
        if not isinstance(srcs, list):
            warns.append(f"new_pages[{i}]: 'sources' must be a list, "
                         "dropped")
            continue
        good = [str(s) for s in srcs if str(s) in indexed]
        for s in srcs:
            if str(s) not in indexed:
                warns.append(f"new_pages[{i}]: source {s!r} not indexed, "
                             "dropped")
        if not good:
            warns.append(f"new_pages[{i}]: no indexed sources, dropped")
            continue
        slug = str(e.get("slug") or "").strip()
        if slug and not _SLUG_RE.match(slug):
            warns.append(f"new_pages[{i}]: slug {slug!r} is not ASCII "
                         "kebab-case, deriving the file name from the title")
            slug = ""
        plan["new_pages"].append({"parent": parent, "title": title,
                                  "kind": kind, "slug": slug or None,
                                  "sources": sorted(set(good))})

    for e in obj.get("remove", []):
        pid = str(e.get("id", ""))
        if pid not in pages:
            warns.append(f"remove: unknown page id {pid!r} dropped")
            continue
        if pages[pid][4] == "index":
            warns.append(f"remove: index page {pid!r} cannot be removed")
            continue
        srcs = set(dbm.page_sources(db, pid))
        live_code = {s for s in srcs if s in indexed
                     and indexed[s] not in NON_CODE_LANGS}
        if not (srcs & deleted) or live_code:
            warns.append(f"remove: page {pid!r} still documents existing "
                         "code (or none of its sources was deleted), kept")
            continue
        plan["remove"].append({"id": pid, "reason": str(e.get("reason")
                                                        or "subject deleted")})
    return plan, errs, warns


def triage(repo: Path, out_dir: Path, db: sqlite3.Connection,
           changes: dict, dirty: dict,
           lang: str = dbm.DEFAULT_LANG) -> tuple[dict | None, list]:
    """One triage task packet (plus one retry) deciding (b) and (c).
    Returns (validated plan or None on failure, warnings). Raises
    tasks.TasksPending when a packet is outstanding."""
    out_dir = Path(out_dir)
    plan_path = out_dir / dbm.STATE_DIR / "update_plan.json"
    flow = planner._load_flow(db, "triage_flow") or \
        {"attempt": 0, "errs": [], "warns": []}

    ready = tasks.ready(db, out_dir, kinds={tasks.KIND_TRIAGE})
    if ready:
        rec = tasks.consume(db, out_dir, ready[0]["id"])
        attempt = rec["attempt"]
        flow["attempt"] = attempt
        plan = None
        if rec["done_status"] == "error":
            errs = [f"subagent error: {rec['error'] or 'unknown error'}"]
            tasks.write_log(out_dir, rec["id"], False, rec["error"] or "")
        else:
            raw = tasks.result_text(out_dir, rec["id"])
            tasks.write_log(out_dir, rec["id"], True, raw or "")
            obj = None
            if raw is not None:
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    m = re.search(r"\{.*\}", raw, re.DOTALL)
                    try:
                        obj = json.loads(m.group(0)) if m else None
                    except json.JSONDecodeError:
                        obj = None
            if not isinstance(obj, dict):
                errs = ["triage answer is not valid JSON"]
            else:
                plan, errs, warns = validate_triage(
                    db, obj, changes, set(dirty["pages"]))
                flow["warns"] = warns
                if not errs:
                    # Persist the artifact the packet produced.
                    plan_path.write_text(json.dumps(
                        obj, indent=2, ensure_ascii=False))
                    planner._save_flow(db, "triage_flow", None)
                    return plan, warns
        flow["errs"] = errs
        if attempt >= 2:
            warns = flow["warns"]
            planner._save_flow(db, "triage_flow", None)
            return None, warns + errs
        # else: fall through and issue the retry packet below.
    else:
        live = tasks.live(db, out_dir, kinds={tasks.KIND_TRIAGE})
        if live:
            raise tasks.TasksPending(
                [tasks.summary(db, out_dir, live[0]["id"])])

    attempt = flow["attempt"] + 1
    blob = gitutil.blob_base(repo, gitutil.head_sha(repo)) \
        or "(use repo-relative links)"
    ctx = {
        "repo": str(Path(repo).resolve()),
        "out": str(out_dir.resolve()),
        "plan_path": str(plan_path.resolve()),
        "blob_base": blob,
        "changed": _bullets(changes["changed"]),
        "added": _bullets(changes["added"]),
        "deleted": _bullets(changes["deleted"]),
        "selected": _page_map_text(db, dirty["pages"]),
        "candidates": _page_map_text(db, dirty["candidates"]),
        "uncovered": _bullets(dirty["uncovered"]),
        "catalog": _catalog(db),
    }
    prompt = planner.render_template("update_triage.md", ctx, lang) \
        + planner.scope_rule(db, lang)
    if attempt > 1:
        prompt += ("\n\n## Previous attempt was invalid\n\n"
                   + "\n".join(f"- {e}" for e in flow["errs"])
                   + "\n\nReturn valid JSON only.")
    plan_path.unlink(missing_ok=True)
    print(f"update: task packet update-triage-a{attempt} issued "
          "(waiting for a subagent) ...", flush=True)
    flow["attempt"] = attempt
    planner._save_flow(db, "triage_flow", flow)
    pkt = tasks.issue(db, out_dir, task_id=f"update-triage-a{attempt}",
                      kind=tasks.KIND_TRIAGE, prompt=prompt,
                      title="triage the incremental update",
                      attempt=attempt)
    raise tasks.TasksPending([pkt])


# --- applying structural edits (no renumbering) --------------------------------

_SLUG_RE = re.compile(r"^[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*$")


def _slug(title: str) -> str:
    """ASCII file-name slug of a title. A title with no ASCII letters or
    digits (e.g. Japanese) yields the fixed "Page" — the id prefix keeps the
    file name unique."""
    return re.sub(r"[^A-Za-z0-9]+", "-", title).strip("-") or "Page"


def add_page(db: sqlite3.Connection, parent: str | None, title: str,
             kind: str, sources: list[str], slug: str | None = None,
             title_lang: str = dbm.DEFAULT_LANG) -> dict:
    """Insert a page with the next free id under `parent` (existing pages
    are never renumbered). A leaf parent becomes a section. The file name
    uses `slug` (validated ASCII kebab-case, Title-Cased like planner file
    names: `error-recovery` -> `Error-Recovery`) when given, else the
    title. `title_lang` is the language `title` is written in."""
    if parent is None:
        sibs = [r[0] for r in db.execute(
            "SELECT id FROM pages WHERE parent IS NULL")]
    else:
        sibs = [r[0] for r in db.execute(
            "SELECT id FROM pages WHERE parent=?", (parent,))]
    nums = [_numkey(s)[-1] for s in sibs]
    n = max(nums, default=0) + 1
    pid = f"{parent}.{n}" if parent else str(n)
    while db.execute("SELECT 1 FROM pages WHERE id=?", (pid,)).fetchone():
        n += 1
        pid = f"{parent}.{n}" if parent else str(n)
    if slug and _SLUG_RE.match(slug):
        slug = "-".join(w[:1].upper() + w[1:] for w in slug.split("-"))
    else:
        slug = _slug(title)
    name = f"{pid}-{slug}.md"
    if parent:
        pfile = db.execute("SELECT file FROM pages WHERE id=?",
                           (parent,)).fetchone()[0]
        pdir = pfile[:-3] if pfile.endswith(".md") else pfile
        f = f"{pdir}/{name}"
        db.execute("UPDATE pages SET kind='section' "
                   "WHERE id=? AND kind='leaf'", (parent,))
    else:
        f = name
    db.execute("INSERT INTO pages(id,title,file,parent,kind,status,attempts,"
               "title_lang) VALUES(?,?,?,?,?,'pending',0,?)",
               (pid, title, f, parent, kind, title_lang))
    for s in sources:
        db.execute("INSERT OR IGNORE INTO page_sources(page_id,src) "
                   "VALUES(?,?)", (pid, s))
    return {"id": pid, "title": title, "file": f, "parent": parent,
            "kind": kind, "sources": list(sources)}


def _subtree(db: sqlite3.Connection, pid: str) -> list[str]:
    out, stack = [], [pid]
    while stack:
        cur = stack.pop()
        out.append(cur)
        stack.extend(r[0] for r in db.execute(
            "SELECT id FROM pages WHERE parent=?", (cur,)))
    return out


def remove_page(db: sqlite3.Connection, out_dir: Path, pid: str) -> list[dict]:
    """Delete a page and its subtree: files on disk and DB rows. Returns the
    removed rows."""
    removed = []
    ids = _subtree(db, pid)
    # Children first so the self-referencing FK holds.
    for cur in sorted(ids, key=lambda x: -x.count(".")):
        row = db.execute("SELECT id,title,file,parent,kind FROM pages "
                         "WHERE id=?", (cur,)).fetchone()
        if not row:
            continue
        removed.append(dict(zip(("id", "title", "file", "parent", "kind"),
                                row)))
        target = (out_dir / row[2]).resolve()
        if target.is_relative_to(out_dir.resolve()):
            target.unlink(missing_ok=True)
        db.execute("DELETE FROM page_sources WHERE page_id=?", (cur,))
        db.execute("DELETE FROM pages WHERE id=?", (cur,))
    # Parent that lost its last child stays a section — it is regenerated
    # (linker) and still documents its own sources.
    return removed


_BODY_LINK = re.compile(r"\[[^\]]*\]\(([^)]+)\)")


def pages_linking_to(db: sqlite3.Connection, out_dir: Path,
                     files: set[str]) -> set[str]:
    """Pages whose body links (outside <details>) resolve to any of `files`
    (paths relative to OUT)."""
    targets = {str((out_dir / f).resolve()) for f in files}
    hits = set()
    for pid, f in db.execute("SELECT id, file FROM pages"):
        path = out_dir / f
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        body = re.sub(r"<details>.*?</details>", "", text, flags=re.DOTALL)
        for m in _BODY_LINK.finditer(body):
            t = m.group(1).split("#", 1)[0]
            if t and str((path.parent / t).resolve()) in targets:
                hits.add(pid)
                break
    return hits


def _sync_structure_json(out_dir: Path, added: list[dict],
                         removed: list[dict], kinds: dict) -> None:
    """Keep the planner's structure.json artifact in step with page
    additions/removals (other fields of existing entries preserved)."""
    sp = out_dir / dbm.STATE_DIR / "structure.json"
    if not sp.is_file() or not (added or removed):
        return
    try:
        obj = json.loads(sp.read_text())
        pages = obj["pages"]
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        return
    gone = {r["id"] for r in removed}
    pages = [p for p in pages if p.get("id") not in gone]
    for p in pages:
        if p.get("id") in kinds:
            p["kind"] = kinds[p["id"]]
    pages += [{k: a[k] for k in ("id", "title", "file", "parent", "kind",
                                 "sources")} for a in added]
    obj["pages"] = pages
    sp.write_text(json.dumps(obj, indent=2))


# --- entry point ---------------------------------------------------------------------

def _load_json_state(db, key, default):
    try:
        v = json.loads(dbm.get_state(db, key) or "null")
    except json.JSONDecodeError:
        v = None
    return v if v is not None else default


def update(repo: str | Path, out_dir: str | Path, db: sqlite3.Connection,
           dep_depth: int = 1, full: bool = False,
           lang: str = dbm.DEFAULT_LANG, patch: bool = True) -> dict:
    """Incremental update entry point. Returns a summary dict — or raises
    tasks.TasksPending when a triage or page packet is outstanding.

    The wiki is written in `lang`: pages the change selects are regenerated
    in it, and every other 'done' page in another language is translated."""
    from . import generator
    repo = Path(repo)
    out_dir = Path(out_dir)
    # Reuse the excludes recorded at scan time so the index stays consistent.
    saved_excludes = set(json.loads(
        dbm.get_state(db, "excludes") or "[]"))

    flow = planner._load_flow(db, "update_flow")
    if full or (flow is not None and flow.get("mode") == "full"):
        if flow is None or flow.get("mode") != "full":
            indexer.scan(repo, db, out_dir=out_dir,
                         excludes=saved_excludes)
            planner.plan(repo, out_dir, db, lang=lang)
            db.execute("UPDATE pages SET status='pending', attempts=0")
            db.commit()
            planner._save_flow(db, "update_flow", {"mode": "full"})
        stats = generator.generate(repo, out_dir, db, lang=lang,
                                   patch=patch)
        planner._save_flow(db, "update_flow", None)
        # Only advance the baseline when the run was clean.
        if not stats.get("aborted") and not stats.get("failed"):
            sha = gitutil.head_sha(repo)
            if sha:
                dbm.set_state(db, "last_generated_sha", sha)
            db.execute("DELETE FROM state WHERE key IN "
                       "('pending_changes','pending_feedback')")
            db.commit()
        return {"mode": "full", "reason": "--full", "stats": stats}

    resuming = flow is not None and flow.get("mode") == "incremental"
    if resuming:
        # A previous invocation of this same update stopped at the
        # generation packets: detection, triage and materialization are
        # already persisted — go straight to the generation half.
        changes = flow["changes"]
        triage_status = flow["triage"]
        warnings = flow["warnings"]
        uncovered = flow["uncovered"]
        reasons = {k: list(v) for k, v in flow["reasons"].items()}
        feedback_state = _load_json_state(db, "pending_feedback", {})
        prev_failed = set()
    else:
        # 1. Change detection (scan applies every exclude rule).
        # The pre-scan `files` table is a trustworthy "before" only if the last
        # scan was one whose changes were captured (by update or a full run).
        last_scan = dbm.get_state(db, "last_scanned_sha")
        trust = last_scan is not None and last_scan in (
            dbm.get_state(db, "last_generated_sha"),
            dbm.get_state(db, "changes_captured_sha"))
        before = _files_snapshot(db)
        scan_res = indexer.scan(repo, db, out_dir=out_dir,
                                excludes=saved_excludes)
        after = _files_snapshot(db)
        fresh = detect_changes(db, repo, before, after, out_dir=out_dir,
                               trust_index=trust)
        changes = _merge_changes(_load_json_state(db, "pending_changes", None),
                                 fresh, after, scope.saved(db))
        # Persist before any agent call: an aborted triage loses nothing.
        if not _changes_empty(changes):
            dbm.set_state(db, "pending_changes", json.dumps(changes))
        dbm.set_state(db, "changes_captured_sha", scan_res["sha"])
        feedback_state: dict = _load_json_state(db, "pending_feedback", {})
        # May predate the test-file rule or the current source scope.
        for fb in feedback_state.values():
            if isinstance(fb, dict) and isinstance(fb.get("files"), list):
                fb["files"] = [f for f in fb["files"]
                               if not indexer.is_test_file(f)
                               and scope.contains(f, scope.saved(db))]

        leftover = {r[0] for r in db.execute(
            "SELECT id FROM pages WHERE status!='done'")}
        if _changes_empty(changes) and not leftover and \
                not generator.translation_candidates(db, out_dir, lang):
            sha = gitutil.head_sha(repo)
            if sha:
                dbm.set_state(db, "last_generated_sha", sha)
            db.execute("DELETE FROM state WHERE key IN "
                       "('pending_changes','pending_feedback')")
            db.commit()
            return {"mode": "noop"}

        reasons: dict[str, list[str]] = {
            k: [] for k in ("metadata", "agent", "new", "parent-of-new",
                            "removed", "linker", "leftover-pending")}
        feedback: dict[str, dict] = {}
        triage_status = "skipped"
        warnings: list[str] = []
        uncovered: list[str] = []
        retained = None
        prev_failed: set[str] = set()

        if not _changes_empty(changes):
            dirty = compute_dirty(db, changes, dep_depth)
            uncovered = dirty["uncovered"]
            # (a) metadata.
            for pid, files in dirty["pages"].items():
                reasons["metadata"].append(pid)
                feedback[pid] = {"files": files,
                                 "reason": "its recorded source files changed"}

            # (b)+(c) triage.
            plan, warnings = triage(repo, out_dir, db, changes, dirty,
                                    lang=lang)
            touched = changes["changed"] + changes["added"] + changes["deleted"]
            added_rows, removed_rows = [], []
            if plan is None:
                triage_status = "failed"
                # Keep uncovered code queued so the next update re-triages it
                # (it maps to no page, so retrying costs no page regeneration).
                if uncovered:
                    retained = {"changed": [], "added": uncovered, "deleted": []}
            else:
                triage_status = "ok"
                for e in plan["related"]:
                    reasons["agent"].append(e["id"])
                    feedback[e["id"]] = {"files": touched,
                                         "reason": e["reason"]}
                for e in plan["assign"]:
                    db.execute("INSERT OR IGNORE INTO page_sources(page_id,src) "
                               "VALUES(?,?)", (e["page"], e["file"]))
                    fb = feedback.setdefault(
                        e["page"], {"files": [], "reason":
                                    "new files were assigned to this page"})
                    fb["files"] = sorted(set(fb["files"]) | {e["file"]})
                    if e["page"] not in reasons["metadata"] + reasons["agent"]:
                        reasons["agent"].append(e["page"])
                for e in plan["new_pages"]:
                    row = add_page(db, e["parent"], e["title"], e["kind"],
                                   e["sources"], slug=e.get("slug"),
                                   title_lang=lang)
                    added_rows.append(row)
                    reasons["new"].append(row["id"])
                    par = row["parent"]
                    if par and (out_dir / db.execute(
                            "SELECT file FROM pages WHERE id=?",
                            (par,)).fetchone()[0]).is_file():
                        if par not in reasons["parent-of-new"]:
                            reasons["parent-of-new"].append(par)
                        fb = feedback.setdefault(par, {"files": [], "reason": ""})
                        fb["reason"] = "; ".join(filter(None, [
                            fb["reason"],
                            f"new child page {row['id']} \"{row['title']}\" "
                            "was added — link it from this page"]))
                for e in plan["remove"]:
                    if not db.execute("SELECT 1 FROM pages WHERE id=?",
                                      (e["id"],)).fetchone():
                        continue  # already removed as part of a subtree
                    rows = remove_page(db, out_dir, e["id"])
                    removed_rows += rows
                    reasons["removed"] += [r["id"] for r in rows]
                gone = {r["id"] for r in removed_rows}
                for pid in gone:
                    feedback.pop(pid, None)
                    feedback_state.pop(pid, None)
                    for k in reasons:
                        if k != "removed" and pid in reasons[k]:
                            reasons[k].remove(pid)
                if removed_rows:
                    for pid in pages_linking_to(
                            db, out_dir, {r["file"] for r in removed_rows}):
                        reasons["linker"].append(pid)
                        fb = feedback.setdefault(pid, {"files": [],
                                                       "reason": ""})
                        fb["reason"] = "; ".join(filter(None, [
                            fb["reason"], "it links to removed page(s) "
                            + ", ".join(sorted(gone)) + " — drop those links"]))
                kinds = {r[0]: r[1] for r in db.execute(
                    "SELECT id, kind FROM pages")}
                _sync_structure_json(out_dir, added_rows, removed_rows, kinds)
                covered = {r[0] for r in db.execute(
                    "SELECT src FROM page_sources")}
                uncovered = [f for f in uncovered if f not in covered]

            # Materialize: selected pages -> pending, feedback persisted; the
            # change set is now fully represented in the DB. Pages that failed
            # in an earlier run are remembered first: they get a full rewrite,
            # not another patch attempt.
            for (pid,) in db.execute(
                    "SELECT id FROM pages WHERE status='failed'").fetchall():
                if pid in feedback:
                    prev_failed.add(pid)
            for pid in feedback:
                db.execute("UPDATE pages SET status='pending', attempts=0 "
                           "WHERE id=?", (pid,))
            for pid, fb in feedback.items():
                old = feedback_state.get(pid)
                if old:
                    fb = {"files": sorted(set(old.get("files", []))
                                          | set(fb["files"])),
                          "reason": "; ".join(dict.fromkeys(filter(None, [
                              old.get("reason"), fb["reason"]])))}
                feedback_state[pid] = fb
            db.commit()
            dbm.set_state(db, "pending_feedback", json.dumps(feedback_state))
            if retained:
                dbm.set_state(db, "pending_changes", json.dumps(retained))
            else:
                db.execute("DELETE FROM state WHERE key='pending_changes'")
                db.commit()

        planner._save_flow(db, "update_flow", {
            "mode": "incremental", "changes": changes,
            "triage": triage_status, "warnings": warnings,
            "uncovered": uncovered, "reasons": reasons})

    # Everything not 'done' is regenerated (incl. leftovers of aborted runs).
    pending = {r[0] for r in db.execute(
        "SELECT id FROM pages WHERE status!='done'")}
    selected = {p for k in reasons for p in reasons[k]}
    reasons["leftover-pending"] = sorted(pending - selected,
                                         key=_numkey)
    gen_feedback = {}
    for pid in pending:
        f = db.execute("SELECT file FROM pages WHERE id=?",
                       (pid,)).fetchone()[0]
        if not (out_dir / f).is_file():
            continue  # no existing page to refresh -> fresh template
        fb = feedback_state.get(pid)
        if fb:
            fb = dict(fb)
        else:
            # Left over from an aborted run with no recorded change (e.g.
            # `generate --reset`): there is no diff to patch from, so the
            # page is rewritten against the current code.
            fb = {"files": [], "reason": LEFTOVER_REASON, "rewrite": True}
        if pid in prev_failed or db.execute(
                "SELECT 1 FROM pages WHERE id=? AND status='failed'",
                (pid,)).fetchone():
            fb["rewrite"] = True
        gen_feedback[pid] = fb

    to_translate = generator.translation_candidates(db, out_dir, lang)
    stats = generator.generate(repo, out_dir, db, only_pages=pending,
                               feedback=gen_feedback, lang=lang,
                               patch=patch)
    planner._save_flow(db, "update_flow", None)
    translated = {r[0] for r in db.execute(
        "SELECT id FROM pages WHERE status='done' AND lang=?", (lang,))
        if r[0] in to_translate}

    done = {r[0] for r in db.execute(
        "SELECT id FROM pages WHERE status='done'")}
    feedback_state = {p: v for p, v in feedback_state.items()
                      if p not in done and p in pending}
    clean = not stats.get("aborted") and not stats.get("failed")
    if clean:
        sha = gitutil.head_sha(repo)
        if sha:
            dbm.set_state(db, "last_generated_sha", sha)
        db.execute("DELETE FROM state WHERE key='pending_feedback'")
        db.commit()
    else:
        dbm.set_state(db, "pending_feedback", json.dumps(feedback_state))

    return {
        "mode": "incremental",
        "changed": len(changes["changed"]),
        "added": len(changes["added"]),
        "deleted": len(changes["deleted"]),
        "triage": triage_status,
        "triage_warnings": warnings,
        "pages": {k: sorted(set(v), key=_numkey) for k, v in reasons.items()
                  if v},
        "regenerated": sorted(pending, key=_numkey),
        "translated": sorted(translated, key=_numkey),
        "uncovered_files": uncovered,
        "stats": stats,
    }
