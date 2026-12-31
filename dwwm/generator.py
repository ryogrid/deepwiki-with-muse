"""Page generation loop: one task packet per page attempt, children
before parents (see tasks.py for the packet protocol). A page that fails
an attempt is deferred rather than retried immediately; when it has
exhausted its attempts it is marked failed, and consecutive terminal
failures trip the circuit breaker. The loop spans command invocations:
one invocation consumes every completed packet (validation and
bookkeeping exactly as the old in-process loop did), then issues packets
for all pages still needing work and stops with exit code 3. Run
statistics accumulate in the db state table for the duration of a flow.
Progress snapshot after every task."""

import difflib
import json
import os
import re
import shlex
import sqlite3
from pathlib import Path

from . import db as dbm, gitutil, indexer, mermaid, planner, scope, tasks

MAX_ATTEMPTS = 2            # total attempts per page
CB_THRESHOLD = 3            # consecutive failures before aborting the run
MIN_PAGE_LINES = 30


def _progress(msg: str) -> None:
    """One progress line on stdout, flushed so it shows up while running."""
    print(msg, flush=True)


def _fmt_secs(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 60}m{sec % 60:02d}s" if sec >= 60 else f"{sec}s"


def _page_row(db, pid) -> dict:
    r = db.execute(
        "SELECT id,title,file,parent,kind,status,attempts,lang,title_lang "
        "FROM pages WHERE id=?", (pid,)).fetchone()
    return dict(id=r[0], title=r[1], file=r[2], parent=r[3], kind=r[4],
                status=r[5], attempts=r[6], lang=r[7], title_lang=r[8])


def page_order(db: sqlite3.Connection) -> list[str]:
    """Children before parents (post-order), index (kind='index') last."""
    rows = db.execute(
        "SELECT id,parent,kind FROM pages").fetchall()
    children: dict[str | None, list[str]] = {}
    kinds = {}
    for pid, parent, kind in rows:
        children.setdefault(parent, []).append(pid)
        kinds[pid] = kind

    order: list[str] = []

    def visit(pid: str):
        for c in sorted(children.get(pid, []),
                        key=lambda x: [int(i) for i in x.split(".")]):
            visit(c)
        order.append(pid)

    for pid in sorted(children.get(None, []),
                      key=lambda x: [int(i) for i in x.split(".")]):
        visit(pid)
    # Index pages last regardless.
    order.sort(key=lambda p: kinds[p] == "index")
    return order


def is_wiki_url_link(target: str, wiki_rels) -> bool:
    """True when `target` is an http(s) URL that points at one of the wiki's
    own page files (e.g. a GitHub blob URL). Links between wiki pages must be
    relative paths, never URLs."""
    if not target.startswith(("http://", "https://")):
        return False
    url_path = target.split("?", 1)[0].split("#", 1)[0]
    return any(url_path.endswith("/" + rel) for rel in wiki_rels)


def validate_page(path: Path, page: dict,
                  planned: set[str] | None = None) -> list[str]:
    """Structural validation of a written wiki page. Returns error list.

    `planned` is the set of resolved absolute paths of every page in the
    structure — a link to a page that is planned but not yet generated is
    valid, because pages are written sequentially during a run.
    """
    errs: list[str] = []
    if not path.is_file():
        return [f"page file not written: {path}"]
    text = path.read_text(errors="replace")
    lines = text.splitlines()
    if len(lines) < MIN_PAGE_LINES:
        errs.append(f"page too short ({len(lines)} lines, min {MIN_PAGE_LINES})")
    if not lines or not lines[0].startswith("# "):
        errs.append("first line must be '# <Title>'")
    elif page.get("title"):
        h1 = lines[0].lstrip("# ").strip().lower()
        title = page["title"].lower()
        if title not in h1 and h1 not in title:
            errs.append(f"H1 {lines[0]!r} does not match page title "
                        f"{page['title']!r}")
    if "```mermaid" not in text:
        errs.append("no ```mermaid diagram found (at least one required)")
    # Fence balance.
    fences = [l for l in lines if l.strip().startswith("```")]
    if len(fences) % 2:
        errs.append("unbalanced code fences")
    # <details> source block.
    if "<details>" not in text:
        errs.append("missing <details> 'Relevant source files' block")
    # Body links (outside <details>) must resolve relative to the page file.
    body = re.sub(r"<details>.*?</details>", "", text, flags=re.DOTALL)
    wiki_rels: set[str] = set()
    if planned and page.get("file"):
        try:
            root = path.resolve().parents[len(Path(page["file"]).parts) - 1]
            wiki_rels = {Path(q).relative_to(root).as_posix()
                         for q in planned if Path(q).is_relative_to(root)}
        except (IndexError, ValueError):
            pass
    for m in re.finditer(r"\[[^\]]*\]\(([^)]+)\)", body):
        target = m.group(1).split("#", 1)[0]
        if is_wiki_url_link(target, wiki_rels):
            errs.append(f"link to wiki page {target!r} must be a relative "
                        f"path from this page, not a URL")
            continue
        if not target or target.startswith(("http://", "https://",
                                            "mailto:", "#", "file:")):
            continue
        resolved = (path.parent / target).resolve()
        if not resolved.exists() and \
                (planned is None or str(resolved) not in planned):
            errs.append(f"broken link {target!r}")
    # Real mermaid parse (same engine GitHub uses) when the vendored
    # node checker is installed.
    for e in mermaid.check_files([path]):
        errs.append(f"mermaid parse error near line {e['line']}: "
                    f"{e['error'][:160]}")
    return errs


_DETAIL_LINK = re.compile(r"\[[^\]]*\]\(([^)]+)\)")


def record_page_sources(path: Path, page_id: str,
                        db: sqlite3.Connection) -> None:
    """Parse the page's <details> source block and store which repo files the
    page actually covers — authoritative input for incremental update."""
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return
    if "<details>" not in text:
        return
    block = text.split("<details>", 1)[1].split("</details>", 1)[0]
    srcs = set()
    for link in _DETAIL_LINK.findall(block):
        # GitHub blob URL -> repo-relative path; relative link -> as-is.
        if "/blob/" in link:
            link = link.split("/blob/", 1)[1]
            link = link.split("/", 1)[1] if "/" in link else link  # drop sha
        link = link.split("#", 1)[0]
        if link and not link.startswith(("http://", "https://", "mailto:")) \
                and not indexer.is_test_file(link):
            srcs.add(link)
    if not srcs:
        # Keep the planner-provided sources rather than wiping coverage.
        return
    db.execute("DELETE FROM page_sources WHERE page_id=?", (page_id,))
    for s in sorted(srcs):
        db.execute(
            "INSERT OR IGNORE INTO page_sources(page_id,src) VALUES(?,?)",
            (page_id, s))
    db.commit()


def _write_progress(db: sqlite3.Connection, out_dir: Path) -> None:
    snapshot = {"pages": [
        {"id": p["id"], "file": p["file"], "status": p["status"],
         "attempts": p["attempts"]}
        for p in (dict(id=r[0], file=r[1], status=r[2], attempts=r[3])
                  for r in db.execute(
                      "SELECT id,file,status,attempts FROM pages"))]}
    (out_dir / ".dwwm" / "progress.json").write_text(
        json.dumps(snapshot, indent=2))


def _numkey(pid: str):
    return [int(x) for x in str(pid).split(".")]


_STAMP_RE = re.compile(r"<sub>Generated by deepwiki-with-muse from")


def _stamp_page(path: Path, repo_label: str, sha: str | None) -> None:
    """Append a 'generated from <repo> @ <short-sha>' footer unless the page
    already carries one. Deterministic — does not rely on the agent.
    Appends rather than rewriting, so existing bytes are untouched."""
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return
    if _STAMP_RE.search(text):
        return
    short = sha[:9] if sha else "unknown"
    sep = "" if text.endswith("\n") else "\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"{sep}\n<sub>Generated by deepwiki-with-muse from "
                f"`{repo_label}` @ `{short}`</sub>\n")


def _stamp_line(text: str) -> str | None:
    """The page's footer stamp line, if any."""
    return next((l for l in text.splitlines() if _STAMP_RE.search(l)), None)


def _strip_stamp(text: str) -> str:
    """`text` without any footer stamp line (and the blank lines before)."""
    kept = [l for l in text.splitlines() if not _STAMP_RE.search(l)]
    return "\n".join(kept).rstrip() + "\n"


def _restamp_page(path: Path, repo_label: str, sha: str | None) -> None:
    """Replace every footer stamp with one fresh stamp for `sha` — unlike
    _stamp_page, a stamp the agent copied or wrote cannot survive."""
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return
    path.write_text(_strip_stamp(text))
    _stamp_page(path, repo_label, sha)


# --- patch-mode page updates ------------------------------------------------

_STAMP_SHA_RE = re.compile(
    r"<sub>Generated by deepwiki-with-muse from `[^`]*` @ `([0-9a-f]{7,40})`")
MAX_DIFF_PATHS = 50  # paths listed in a patch prompt's git diff hint

_DIFF_HINT = {
    "en": {
        "no_files": "There is no code diff for this page — address only "
                    "the reason given at the end of this prompt.",
        "no_base": "No diff base is available for this page — read the "
                   "changed files listed below directly.",
        "same": "The recorded generation commit has no code diff — check "
                "the changed files listed below directly.",
        "cmd": "Run this to see only what changed since the page was "
               "generated (if it fails, read the changed files instead):",
        "stat": "More than {n} files changed: run `git diff --stat {base} "
                "{sha}` first to see the scope.",
    },
    "ja": {
        "no_files": "このページに関係するコード差分はありません — プロンプト"
                    "末尾に書かれた理由にだけ対処してください。",
        "no_base": "このページの差分の基点は利用できません — 下に挙げた変更"
                   "ファイルを直接読んでください。",
        "same": "記録上の生成コミットからのコード差分はありません — 下に"
                "挙げた変更ファイルを直接確認してください。",
        "cmd": "ページ生成以降の変更だけを見るには次を実行してください"
               "(失敗した場合は変更ファイルを直接読んでください):",
        "stat": "{n} 件を超えるファイルが変更されています: まず `git diff "
                "--stat {base} {sha}` で範囲を確認してください。",
    },
}


def _patchable(text: str) -> bool:
    """Minimal structure a page needs for an in-place patch: an H1, exactly
    one <details> source block, and a non-stub length. Full validation
    happens after the edit — an old page that fails it (e.g. links to a
    removed page) is exactly what a patch should fix cheaply."""
    body = _strip_stamp(text)
    lines = body.splitlines()
    if len(lines) < MIN_PAGE_LINES or not lines[0].startswith("# "):
        return False
    if body.count("<details>") != 1 or body.count("</details>") != 1:
        return False
    return body.index("<details>") < body.index("</details>")


def _diff_hint(repo: Path, original: str, files: list[str],
               gen_sha: str | None, lang: str) -> str:
    """How the agent should see what changed: a bounded `git diff` from the
    commit the page was generated at (its footer stamp) to `gen_sha`."""
    t = _DIFF_HINT.get(lang, _DIFF_HINT["en"])
    files = [f for f in files if not indexer.is_test_file(f)]
    if not files:
        return t["no_files"]
    m = _STAMP_SHA_RE.search(original)
    base = m.group(1) if m else None
    if not base or not gen_sha or not gitutil.commit_exists(repo, base):
        return t["no_base"]
    if gen_sha.startswith(base):
        return t["same"]
    sha = gen_sha[:12]
    paths = " ".join(shlex.quote(f) for f in files[:MAX_DIFF_PATHS])
    out = f"{t['cmd']}\n\n```sh\ngit diff {base} {sha} -- {paths}\n```"
    if len(files) > MAX_DIFF_PATHS:
        out += "\n\n" + t["stat"].format(n=MAX_DIFF_PATHS, base=base, sha=sha)
    return out


def _changed_lines(old: str, new: str) -> int:
    """Lines added/removed/replaced between two page bodies."""
    a, b = old.splitlines(), new.splitlines()
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    return sum(max(i2 - i1, j2 - j1)
               for op, i1, i2, j1, j2 in sm.get_opcodes() if op != "equal")


def _final_verdict(final: str) -> str | None:
    """'EDITED' / 'NO_CHANGE' from the subagent's one-line verdict."""
    m = re.search(r"\b(EDITED|NO_CHANGE)\s*:", final or "")
    return m.group(1) if m else None


def _keep_sources(db: sqlite3.Connection, pid: str, old: list[str]) -> None:
    """After an update, re-add previously recorded sources that still exist:
    a patch reads mostly the diff, so the agent's <details> list may omit
    files the page still documents. Deleted files are no longer indexed and
    drop out naturally."""
    indexed = {r[0] for r in db.execute("SELECT path FROM files")}
    for s in old:
        if s in indexed and not indexer.is_test_file(s):
            db.execute("INSERT OR IGNORE INTO page_sources(page_id,src) "
                       "VALUES(?,?)", (pid, s))
    db.commit()


def _finish_update(target: Path, pid: str, db: sqlite3.Connection,
                   mode: str | None, backup: str | None,
                   old_srcs: list[str], final: str, repo_label: str,
                   gen_sha: str | None, stats: dict) -> str:
    """Bookkeeping for a successful page update. Returns the progress
    detail ("patch: 12 lines / 4%, EDITED")."""
    _restamp_page(target, repo_label, gen_sha)
    record_page_sources(target, pid, db)
    if mode == "patch":
        # A patch reads mostly the diff; a rewrite re-reads the sources and
        # may legitimately drop one.
        _keep_sources(db, pid, old_srcs)
    new = _strip_stamp(target.read_text(errors="replace"))
    detail = mode or "rewrite"
    if backup is not None:
        old = _strip_stamp(backup)
        n = _changed_lines(old, new)
        ratio = n / max(len(old.splitlines()), 1)
        stats["changed_lines"] += n
        stats["original_lines"] += len(old.splitlines())
        detail += f": {n} lines / {ratio:.0%}"
    else:
        n = None
    verdict = _final_verdict(final)
    if mode == "patch":
        stats["patched"] += 1
        if n == 0:
            stats["patched_noop"] += 1
        if verdict:
            detail += f", {verdict}"
    else:
        stats["rewritten"] += 1
    return detail


def _h1_title(path: Path) -> str | None:
    try:
        first = path.read_text(errors="replace").split("\n", 1)[0]
    except OSError:
        return None
    if not first.startswith("# "):
        return None
    return first[2:].strip() or None


def translation_candidates(db: sqlite3.Connection, out_dir: Path,
                           lang: str) -> set[str]:
    """'done' pages whose file on disk is in another language — they need
    only a translation, not a regeneration."""
    return {pid for pid, f, plang in db.execute(
        "SELECT id, file, lang FROM pages WHERE status='done'")
        if dbm.page_lang(plang) != lang and (out_dir / f).is_file()}


def _page_context(db: sqlite3.Connection, page: dict) -> dict:
    srcs = dbm.page_sources(db, page["id"])
    page_dir = Path(page["file"]).parent

    def rel_link(pid, title, f):
        # Link targets must be relative to THIS page's directory, not OUT.
        rel = os.path.relpath(f, page_dir if str(page_dir) != "." else ".")
        return f"- [{pid} {title}]({rel})"

    children = [r for r in db.execute(
        "SELECT id,title,file FROM pages WHERE parent=?",
        (page["id"],)).fetchall()]
    children.sort(key=lambda r: _numkey(r[0]))
    siblings = []
    if page.get("parent"):
        siblings = [r for r in db.execute(
            "SELECT id,title,file FROM pages WHERE parent=? AND id!=?",
            (page["parent"], page["id"])).fetchall()]
        siblings.sort(key=lambda r: _numkey(r[0]))
    tops = [r for r in db.execute(
        "SELECT id,title,file FROM pages WHERE parent IS NULL").fetchall()]
    tops.sort(key=lambda r: _numkey(r[0]))
    return {
        "page_id": page["id"],
        "page_title": page["title"],
        "page_file": page["file"],
        "page_kind": page["kind"],
        "sources": "\n".join(f"- `{s}`" for s in srcs) or "- (scan the repo)",
        "children": "\n".join(rel_link(*c) for c in children) or "(none)",
        "siblings": "\n".join(rel_link(*s) for s in siblings) or "(none)",
        "sections": "\n".join(rel_link(*t) for t in tops) or "(none)",
        "blob_base": "",  # filled by caller
        "out": "",        # filled by caller
        "repo": "",       # filled by caller
    }


def _finish_translation(target: Path, stamp_line: str | None,
                        repo_label: str, gen_sha: str | None) -> None:
    """Finish a successful translation: drop every footer stamp from the
    translated text and re-attach the page's ORIGINAL stamp line verbatim
    (a translation changes the language, not the provenance). Without an
    original stamp, stamp the page fresh."""
    body = _strip_stamp(target.read_text(errors="replace"))
    if stamp_line:
        target.write_text(body + "\n" + stamp_line + "\n")
    else:
        target.write_text(body)
        _stamp_page(target, repo_label, gen_sha)


def _update_appendix(fb: dict) -> str:
    """The 'why this page is being refreshed' appendix the update
    templates refer to, appended to patch and rewrite prompts alike."""
    out = "\n\n## Why this page is being refreshed\n\n" \
        + (fb.get("reason") or "(no reason recorded)")
    out += "\n\n## Files changed since the page was generated\n\n"
    files = list(fb.get("files") or [])
    out += "\n".join(f"- `{f}`" for f in files) if files else "(none)"
    return out + "\n"


def _feedback_appendix(errs: list[str], restored: bool) -> str:
    """Validation feedback appended to a retry packet's prompt."""
    out = "\n\n## Previous attempt failed validation\n\n"
    out += "\n".join(f"- {e}" for e in errs)
    if restored:
        out += ("\n\nThe file has been restored to the original page; "
                "rewrite it in full.")
    out += "\n"
    return out


# --- the packet-driven generation loop ------------------------------------
#
# One invocation consumes every completed packet (validation and
# bookkeeping exactly as the old in-process loop did after each agent
# call), then issues packets for all pages still needing work and stops
# (tasks.TasksPending -> exit 3). State that used to live in local
# variables — per-run attempts, last errors, update modes, run statistics,
# the circuit-breaker counter — is persisted in the db `state` table
# under "gen_flow" for the duration of a flow and cleared when a run
# returns normally, so a multi-invocation run reports the same summary a
# single run always did. The breaker counts TERMINAL failures only (a
# page exhausting its attempts), as the old loop did: deferrals never
# trip it, a success resets it.

_PAGE_KINDS = {tasks.KIND_PAGE, tasks.KIND_TRANSLATE, tasks.KIND_PATCH}


def _flow_stats() -> dict:
    return {"done": 0, "translated": 0, "patched": 0, "patched_noop": 0,
            "rewritten": 0, "failed": 0, "deferred": 0, "skipped": 0,
            "aborted": False, "changed_lines": 0, "original_lines": 0,
            "changed_ratio": None, "errors": {}}


def _load_gen_flow(db: sqlite3.Connection, order: list[str],
                   translate: set) -> dict:
    flow = planner._load_flow(db, "gen_flow")
    if flow is not None:
        flow.setdefault("last_mode", {})
        flow.setdefault("terminal", [])
        return flow
    stats = _flow_stats()
    stats["skipped"] = sum(
        1 for p in order
        if p not in translate and _page_row(db, p)["status"] == "done")
    flow = {"stats": stats, "consecutive_failures": 0, "attempts": {},
            "errors": {}, "error_lists": {}, "modes": {}, "last_mode": {},
            "terminal": [], "finished": 0,
            "total": sum(1 for p in order
                         if p in translate
                         or _page_row(db, p)["status"] != "done")}
    planner._save_flow(db, "gen_flow", flow)
    return flow


def _finish_stats(db: sqlite3.Connection, flow: dict) -> dict:
    stats = flow["stats"]
    if stats["original_lines"]:
        stats["changed_ratio"] = round(
            stats["changed_lines"] / stats["original_lines"], 4)
    planner._save_flow(db, "gen_flow", None)
    return stats


def _restore_orig(out_dir: Path, task_id: str, target: Path) -> None:
    """Put back the pre-issue original of a page file (kept beside the
    packet when the driver rewrote the file for the attempt)."""
    orig = tasks.backup_path(out_dir, task_id)
    if orig.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(orig.read_text(errors="replace"))


def _rollback_pending(db: sqlite3.Connection, out_dir: Path) -> None:
    """Abandon every unfulfilled page packet (run aborted): restore the
    page file the driver rewrote for it, drop the packet, and un-count
    the attempt — as if the attempt had never been issued."""
    for rec in tasks.live(db, out_dir, kinds=_PAGE_KINDS):
        pid = rec["context"].get("pid")
        if pid:
            page = _page_row(db, pid)
            if page:
                _restore_orig(out_dir, rec["id"],
                              (out_dir / page["file"]).resolve())
                db.execute("UPDATE pages SET attempts=MAX(attempts-1,0) "
                           "WHERE id=?", (pid,))
        tasks.backup_path(out_dir, rec["id"]).unlink(missing_ok=True)
        tdir = tasks.tasks_dir(out_dir)
        for suffix in (".json", ".prompt.md", ".result.json", ".done.json"):
            (tdir / f"{rec['id']}{suffix}").unlink(missing_ok=True)
        db.execute("DELETE FROM tasks WHERE id=?", (rec["id"],))
    db.commit()


def _consume_packet(db: sqlite3.Connection, out_dir: Path, rec: dict,
                    planned: set, repo_label: str, gen_sha: str | None,
                    lang: str, flow: dict) -> None:
    """Fold one completed page packet into the run: validate the produced
    file and do the success/failure bookkeeping the old loop did after
    each agent call. Mutates flow (stats, breaker, errors, modes)."""
    stats = flow["stats"]
    ctx = rec["context"]
    pid = ctx["pid"]
    page = _page_row(db, pid)
    is_tr = bool(ctx.get("is_translate"))
    mode = ctx.get("mode")
    is_update = ctx.get("start_status") is not None
    old_sources = list(ctx.get("old_sources") or [])
    target = (out_dir / page["file"]).resolve()
    orig = tasks.backup_path(out_dir, rec["id"])
    backup_text = orig.read_text(errors="replace") if orig.is_file() \
        else None
    final = tasks.result_text(out_dir, rec["id"]) or ""

    if rec["done_status"] == "error":
        errs = [f"subagent error: {rec['error'] or 'unknown error'}"]
    else:
        errs = []
    if target.is_relative_to(out_dir):
        verrs = validate_page(
            target,
            {**page, "title": ""} if ctx.get("retitle") else page,
            planned)
        if not verrs and not is_tr:  # a translation keeps the links it finds
            verrs = scope.page_errors(
                target.read_text(errors="replace"), scope.saved(db),
                dbm.get_state(db, "repo_root"))
        errs = verrs or errs
    tasks.write_log(out_dir, rec["id"], not errs,
                    "\n".join(errs) if errs else final)
    attempt_no = rec["attempt"]

    if not errs:
        if is_tr:
            stamp = _stamp_line(backup_text) if backup_text else None
            _finish_translation(target, stamp, repo_label, gen_sha)
            stats["translated"] += 1
            detail = "translated"
        elif is_update:
            detail = _finish_update(target, pid, db, mode, backup_text,
                                    old_sources, final, repo_label,
                                    gen_sha, stats)
            stats["done"] += 1
        else:
            _stamp_page(target, repo_label, gen_sha)
            record_page_sources(target, pid, db)
            stats["done"] += 1
            detail = "ok"
        if ctx.get("retitle") and mode != "patch":
            # The written H1 is the page's title in the new language
            # (a patch never changes the H1, so it is excluded).
            h1 = _h1_title(target)
            if h1:
                db.execute("UPDATE pages SET title=?, title_lang=? "
                           "WHERE id=?", (h1, lang, pid))
        db.execute("UPDATE pages SET status='done', lang=? WHERE id=?",
                   (lang, pid))
        db.commit()
        flow["consecutive_failures"] = 0
        flow["errors"].pop(pid, None)
        flow["error_lists"].pop(pid, None)
        flow["modes"].pop(pid, None)
        flow["finished"] += 1
        _progress(f"generate: [{flow['finished']}/{flow['total']}] "
                  f"{pid} — {detail}")
    else:
        flow["errors"][pid] = "; ".join(errs[:3])
        flow["error_lists"][pid] = errs[:5]
        stats["errors"][pid] = flow["errors"][pid]
        terminal = attempt_no >= MAX_ATTEMPTS
        if is_tr:
            # A failed translation leaves the original page standing:
            # restore it and keep the page 'done' in its old language.
            if backup_text is not None:
                _restore_orig(out_dir, rec["id"], target)
            if terminal:
                stats["failed"] += 1
                flow["consecutive_failures"] += 1
                flow["terminal"].append(pid)
                detail = "failed"
            else:
                stats["deferred"] += 1
                detail = "deferred"
        else:
            if mode == "patch":
                # The file may be half-edited: restore it, and let the
                # retry rewrite the page from scratch.
                if backup_text is not None:
                    _restore_orig(out_dir, rec["id"], target)
                flow["modes"][pid] = "rewrite"
            elif is_update and backup_text is not None:
                # A failed rewrite must not leave a stamp-less copy that
                # a later scan would take for an undocumented change.
                _restore_orig(out_dir, rec["id"], target)
            if terminal:
                db.execute(
                    "UPDATE pages SET status='failed' WHERE id=?", (pid,))
                db.commit()
                stats["failed"] += 1
                flow["consecutive_failures"] += 1
                flow["terminal"].append(pid)
                detail = "failed"
            else:
                stats["deferred"] += 1
                detail = "deferred"
        flow["finished"] += 1
        _progress(f"generate: [{flow['finished']}/{flow['total']}] "
                  f"{pid} — {detail}: {flow['errors'][pid]}")
    orig.unlink(missing_ok=True)
    _write_progress(db, out_dir)


def _issue_packet(db: sqlite3.Connection, out_dir: Path, repo: Path,
                  pid: str, page: dict, *, is_tr: bool, blob: str,
                  gen_sha: str | None, repo_label: str,
                  flow: dict, feedback: dict, patch: bool,
                  lang: str) -> dict | None:
    """Prepare and issue the next packet for one page. Returns the packet
    summary, or None when the page needs no packet (its file escapes
    OUT)."""
    stats = flow["stats"]
    target = (out_dir / page["file"]).resolve()
    if not target.is_relative_to(out_dir):
        db.execute("UPDATE pages SET status='failed' WHERE id=?", (pid,))
        db.commit()
        stats["failed"] += 1
        flow["consecutive_failures"] += 1
        return None

    attempt_no = flow["attempts"].get(pid, 0) + 1
    fb = feedback.get(pid)
    is_update = fb is not None and not is_tr
    retitle = is_tr or dbm.page_lang(page["title_lang"]) != lang

    start_status = None
    old_sources: list[str] = []
    backup_text = None
    if is_tr:
        backup_text = target.read_text(errors="replace")
    elif is_update:
        start_status = page["status"]
        old_sources = dbm.page_sources(db, pid)
        if target.is_file():
            backup_text = target.read_text(errors="replace")
        if pid not in flow["modes"]:
            flow["modes"][pid] = (
                "patch" if patch and backup_text is not None
                and not fb.get("rewrite")
                and page["status"] != "failed"
                and dbm.page_lang(page["lang"]) == lang
                and _patchable(backup_text)
                else "rewrite")
    mode = flow["modes"].get(pid)

    task_id = (f"translate-{pid}-a{attempt_no}" if is_tr
               else f"page-{pid}-a{attempt_no}")
    ctx_out = {"pid": pid, "mode": mode, "is_translate": is_tr,
               "retitle": retitle, "old_sources": old_sources,
               "start_status": start_status}

    if backup_text is not None:
        # The subagent works on a stamp-less copy; the full original is
        # kept beside the packet for restore/finish bookkeeping.
        tasks.tasks_dir(out_dir).mkdir(parents=True, exist_ok=True)
        tasks.backup_path(out_dir, task_id).write_text(backup_text)
        target.write_text(_strip_stamp(backup_text))

    ctx = _page_context(db, page)
    ctx.update(repo=str(repo), out=str(out_dir), blob_base=blob,
               page_abs=str(target))
    if is_tr:
        prompt = planner.render_template(
            "translate_page.md", ctx, lang,
            conventions="conventions_translate.md")
    elif mode == "patch":
        diff_files = [f for f in fb.get("files") or []
                      if f in dbm.page_sources(db, pid)]
        ctx["diff_hint"] = _diff_hint(repo, backup_text or "", diff_files,
                                      gen_sha, lang)
        prompt = planner.render_template("update_patch.md", ctx, lang)
        prompt += _update_appendix(fb)
        prompt += ("\n\nReminder: report exactly ONE line as your result "
                   "— `EDITED: …` or `NO_CHANGE: …` — and nothing else.\n")
    elif is_update:
        prompt = planner.render_template("update_page.md", ctx, lang)
        prompt += _update_appendix(fb)
    else:
        name = "page_section.md" if page["kind"] in ("section", "index") \
            else "page_leaf.md"
        prompt = planner.render_template(name, ctx, lang)
    if not is_tr:  # a translation reads no source files
        prompt += planner.scope_rule(db, lang)
    prev = flow["error_lists"].get(pid)
    if prev:
        prompt += _feedback_appendix(
            prev, restored=(flow["last_mode"].get(pid) == "patch"
                            and mode == "rewrite"))
    db.execute("UPDATE pages SET attempts=attempts+1 WHERE id=?", (pid,))
    db.commit()
    flow["attempts"][pid] = attempt_no
    label = "translate" if is_tr else mode if is_update else "write"
    flow["last_mode"][pid] = label
    _progress(f"generate: page {pid} \"{page['title']}\" ({label}) ...")
    return tasks.issue(
        db, out_dir, task_id=task_id,
        kind=(tasks.KIND_TRANSLATE if is_tr
              else tasks.KIND_PATCH if mode == "patch"
              else tasks.KIND_PAGE),
        prompt=prompt,
        title=f"{label} page: {page['title']}",
        target_file=str(target), attempt=attempt_no, context=ctx_out)


def generate(repo: str | Path, out_dir: str | Path, db: sqlite3.Connection,
             only_pages=None, max_pages: int | None = None,
             dry_run: bool = False, feedback: dict | None = None,
             lang: str = dbm.DEFAULT_LANG, patch: bool = True) -> dict:
    """Run the generation loop over pending pages. Returns a summary
    dict — or raises tasks.TasksPending when packets are outstanding:
    the caller stops (exit 3) and re-invokes once the orchestrator has
    fulfilled them, and this function then consumes the results and
    continues exactly where the old single-process loop would have.

    Pages are written in `lang`. A 'done' page whose content is in
    another language gets a (much cheaper) translation packet instead of
    a regeneration — also when `only_pages` restricts the regeneration
    set; pending/failed pages are regenerated directly in `lang`.

    A page with `feedback` (an update of an existing page) is refreshed
    in place by targeted edits (update_patch.md) when `patch` is on and
    the file on disk is a structurally sound page in `lang`; otherwise —
    and on a patch attempt that fails validation — it is rewritten
    (update_page.md). Either way a failed update restores the file as it
    was at the start of the run: an update may degrade a page (restore)
    but never silently damage it.

    A failed page is deferred and retried after the other pages of the
    batch, up to MAX_ATTEMPTS per run; CB_THRESHOLD consecutive terminal
    failures abort the run."""
    repo = Path(repo).resolve()
    out_dir = Path(out_dir).resolve()
    gen_sha = gitutil.head_sha(repo)
    blob = gitutil.blob_base(repo, gen_sha) or "(use repo-relative links)"
    repo_label = dbm.get_state(db, "repo_label") or \
        Path(dbm.get_state(db, "repo_root") or repo).name
    order = page_order(db)
    translate = translation_candidates(db, out_dir, lang)
    if only_pages is not None:
        keep_ids = set(only_pages) | translate
        order = [p for p in order if p in keep_ids]
    if max_pages:
        children: dict[str | None, list[str]] = {}
        for r in db.execute("SELECT id, parent FROM pages"):
            children.setdefault(r[1], []).append(r[0])
        keep, frontier = set(), sorted(children.get(None, []),
                                       key=_numkey)
        while frontier and len(keep) < max_pages:
            nxt = []
            for pid in frontier:
                if len(keep) >= max_pages:
                    break
                keep.add(pid)
                nxt += sorted(children.get(pid, []), key=_numkey)
            frontier = nxt
        order = [p for p in order if p in keep or p in translate]
    if dry_run:
        return {"dry_run": True,
                "queue": [f"{p} (translate)" if p in translate else p
                          for p in order
                          if p in translate
                          or _page_row(db, p)["status"] != "done"]}

    planned = {str((out_dir / f).resolve()) for (f,) in
               db.execute("SELECT file FROM pages")}
    flow = _load_gen_flow(db, order, translate)
    stats = flow["stats"]

    # ---- consume phase: fold in every completed packet ----------------
    ready: dict[str, list[dict]] = {}
    for rec in tasks.ready(db, out_dir, kinds=_PAGE_KINDS):
        if rec["context"].get("pid"):
            ready.setdefault(rec["context"]["pid"], []).append(rec)
    tripped = False
    for pid in order:
        for rec in ready.pop(pid, []):
            tasks.consume(db, out_dir, rec["id"])
            _consume_packet(db, out_dir, rec, planned, repo_label,
                            gen_sha, lang, flow)
            if flow["consecutive_failures"] >= CB_THRESHOLD:
                tripped = True
        # On a breaker trip the rest of the ready batch is still folded
        # in (its bookkeeping is complete and its files restored), but
        # nothing new is issued afterwards.
    # Packets for pages outside this invocation's scope: abandon the
    # attempt (restore the file the driver rewrote) and move on.
    for recs in ready.values():
        for rec in recs:
            tasks.consume(db, out_dir, rec["id"])
            pid = rec["context"].get("pid")
            if pid:
                page = _page_row(db, pid)
                if page:
                    _restore_orig(out_dir, rec["id"],
                                  (out_dir / page["file"]).resolve())
            tasks.backup_path(out_dir, rec["id"]).unlink(missing_ok=True)
    if tripped:
        stats["aborted"] = True
        _rollback_pending(db, out_dir)
        return _finish_stats(db, flow)

    # ---- issue phase: a packet for every page still needing work ------
    live_pids = {rec["context"].get("pid") for rec in
                 tasks.live(db, out_dir, kinds=_PAGE_KINDS)}
    issued = []
    for pid in order:
        page = _page_row(db, pid)
        is_done = page["status"] == "done"
        # The candidate set was computed at invocation start; a page
        # translated during this invocation's consume phase is in the
        # target language already and must not be re-issued.
        is_tr = is_done and pid in translate \
            and dbm.page_lang(page["lang"]) != lang
        if is_done and not is_tr:
            continue
        if pid in flow["terminal"]:
            continue  # exhausted its attempts in this run
        if pid in live_pids:
            continue
        if is_tr:
            # A translation candidate whose original no longer validates
            # is not translatable: demote it to a full regeneration.
            target = (out_dir / page["file"]).resolve()
            if validate_page(target, {**page, "title": ""}, planned):
                db.execute("UPDATE pages SET status='pending' "
                           "WHERE id=?", (pid,))
                db.commit()
                page = _page_row(db, pid)
                is_tr = False
        pkt = _issue_packet(db, out_dir, repo, pid, page, is_tr=is_tr,
                            blob=blob, gen_sha=gen_sha,
                            repo_label=repo_label, flow=flow,
                            feedback=feedback or {}, patch=patch,
                            lang=lang)
        if pkt is not None:
            issued.append(pkt)
        if flow["consecutive_failures"] >= CB_THRESHOLD:
            stats["aborted"] = True
            break
    if stats["aborted"]:
        _rollback_pending(db, out_dir)
        return _finish_stats(db, flow)
    if issued or live_pids & set(order):
        planner._save_flow(db, "gen_flow", flow)
        raise tasks.TasksPending(tasks.pending_summaries(db, out_dir))

    return _finish_stats(db, flow)
