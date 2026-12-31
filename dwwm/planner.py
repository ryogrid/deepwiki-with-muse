"""Structure planning: ask the agent for a page tree (structure.json), or
fall back to a deterministic one. Also renders the README index."""

import json
import os
import re
import sqlite3
from pathlib import Path

from . import carryover, db as dbm, gitutil, indexer, scope, tasks

# Prompt templates live per output language: prompts/<lang>/<name>.
PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"
LANG_NAMES = {"en": "English", "ja": "日本語"}

MAX_DIGEST_BYTES = 24 * 1024
MAX_DEPTH = 3
MAX_PAGES_DEFAULT = 120


def render_template(name: str, ctx: dict,
                    lang: str = dbm.DEFAULT_LANG,
                    conventions: str = "conventions.md") -> str:
    """Render prompts/<lang>/<name> prefixed by that language's conventions
    file (`conventions`). `lang_name` is always available to the template."""
    if lang not in LANG_NAMES:
        raise ValueError(f"unsupported wiki language {lang!r}")
    base = PROMPTS_DIR / lang
    tpl = (base / name).read_text()
    conventions = (base / conventions).read_text()
    merged = conventions + "\n\n---\n\n" + tpl
    return merged.format_map(_SafeDict(
        {"lang_name": LANG_NAMES.get(lang, lang), **ctx}))


class _SafeDict(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def scope_rule(db: sqlite3.Connection, lang: str = dbm.DEFAULT_LANG) -> str:
    """The rule appended to the prompts of a wiki with a source scope
    (prompts/<lang>/scope.md); empty for a wiki of the whole repository."""
    includes = scope.saved(db)
    if not includes:
        return ""
    return "\n\n" + (PROMPTS_DIR / lang / "scope.md").read_text().format(
        scope="\n".join(f"- `{i}`" for i in includes))


def repo_digest(repo: str | Path, db: sqlite3.Connection) -> str:
    """Bounded textual digest of the repo for the planning prompt."""
    repo = Path(repo)
    includes = scope.saved(db)
    parts: list[str] = []

    # Directory tree (depth <=3) + per-dir stats from the DB.
    stats: dict[str, list[int]] = {}
    for path, lines in db.execute("SELECT path, lines FROM files"):
        if indexer.is_test_file(path):
            continue  # stale row from an index built before the rule
        d = str(Path(path).parent)
        top = path.split("/")[0] if "/" in path else "(root)"
        key = d if d.count(os.sep) < 2 else "/".join(d.split("/")[:2])
        stats.setdefault(key, [0, 0])
        stats[key][0] += 1
        stats[key][1] += lines or 0
        stats.setdefault(f"TOP::{top}", [0, 0])
        stats[f"TOP::{top}"][0] += 1
        stats[f"TOP::{top}"][1] += lines or 0

    parts.append("## Directory statistics (files, lines of code)\n")
    for d, (n, loc) in sorted(stats.items()):
        if d.startswith("TOP::"):
            continue
        parts.append(f"- `{d}/` — {n} files, ~{loc} LOC")
    parts.append("\n## Top-level overview\n")
    for d, (n, loc) in sorted(stats.items()):
        if d.startswith("TOP::"):
            parts.append(f"- `{d[5:]}` — {n} files, ~{loc} LOC")

    # Compact file-name listing: every top-level entry, plus up to 15 file
    # names per top-level directory (bounded).
    parts.append("\n## File listing (partial)\n")
    by_top: dict[str, list[str]] = {}
    for (path,) in db.execute("SELECT path FROM files ORDER BY path"):
        if indexer.is_test_file(path):
            continue
        top = path.split("/")[0] if "/" in path else "(root)"
        by_top.setdefault(top, []).append(path)
    for top, files in sorted(by_top.items()):
        parts.append(f"### `{top}/`")
        for f in files[:25]:
            parts.append(f"- {f}")
        if len(files) > 25:
            parts.append(f"- … ({len(files) - 25} more)")

    # Manifest heads.
    for name in ("go.mod", "package.json", "pyproject.toml", "Cargo.toml",
                 "setup.py", "Makefile"):
        f = repo / name
        if f.is_file() and scope.contains(name, includes):
            head = "\n".join(f.read_text(errors="replace").splitlines()[:30])
            parts.append(f"\n## {name} (first 30 lines)\n```\n{head}\n```")

    # README head.
    for name in ("README.md", "README", "readme.md"):
        f = repo / name
        if f.is_file() and scope.contains(name, includes):
            head = "\n".join(f.read_text(errors="replace").splitlines()[:80])
            parts.append(f"\n## README (first 80 lines)\n{head}")
            break

    digest = "\n".join(parts)
    return digest[:MAX_DIGEST_BYTES]


_ID_RE = re.compile(r"^\d+(\.\d+)*$")
# File names stay ASCII whatever the output language (titles may not be).
_FILE_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


def validate_structure(obj: dict) -> list[str]:
    """Return a list of validation errors (empty = valid)."""
    errs: list[str] = []
    pages = obj.get("pages")
    if not isinstance(pages, list) or not pages:
        return ["'pages' must be a non-empty list"]
    ids, files = set(), set()
    for i, p in enumerate(pages):
        for k in ("id", "title", "file", "kind", "sources"):
            if k not in p:
                errs.append(f"pages[{i}]: missing '{k}'")
        pid = p.get("id", "")
        if not _ID_RE.match(str(pid)):
            errs.append(f"pages[{i}]: id {pid!r} must look like '2.3.1'")
        if str(pid).count(".") > MAX_DEPTH - 1:
            errs.append(f"pages[{i}]: id {pid!r} deeper than depth {MAX_DEPTH}")
        if p.get("kind") not in ("index", "section", "leaf"):
            errs.append(f"pages[{i}]: bad kind {p.get('kind')!r}")
        if not isinstance(p.get("sources"), list):
            errs.append(f"pages[{i}]: 'sources' must be a list")
        # Path safety: file must be a relative .md path inside OUT.
        f = str(p.get("file", ""))
        fp = Path(f)
        if (not f) or fp.is_absolute() or ".." in fp.parts \
                or not f.endswith(".md"):
            errs.append(f"pages[{i}]: unsafe file path {f!r}")
        elif not _FILE_RE.match(f):
            errs.append(f"pages[{i}]: file {f!r} must use only ASCII "
                        "letters, digits, '.', '_', '-' and '/' (English "
                        "kebab-case, even when titles are not English)")
        if p.get("kind") == "index" and f == "README.md":
            errs.append(f"pages[{i}]: index page must not use README.md "
                        "(it is the auto-generated topic index)")
        if pid in ids:
            errs.append(f"pages[{i}]: duplicate id {pid!r}")
        if f in files:
            errs.append(f"pages[{i}]: duplicate file {f!r}")
        ids.add(pid)
        files.add(f)
    idx = [p for p in pages if p.get("kind") == "index"]
    if len(idx) != 1:
        errs.append(f"expected exactly one 'index' page, got {len(idx)}")
    for p in pages:
        parent = p.get("parent")
        if parent and parent not in ids:
            errs.append(f"page {p['id']}: parent {parent!r} not in page set")
        elif parent and not str(p["id"]).startswith(parent + "."):
            errs.append(f"page {p['id']}: id does not extend parent {parent!r}")
        # Cycle check: follow parent chain; must terminate in ≤ len(pages).
        seen, cur = set(), p.get("parent")
        by_id = {q["id"]: q for q in pages}
        while cur:
            if cur in seen:
                errs.append(f"page {p['id']}: parent cycle via {cur!r}")
                break
            seen.add(cur)
            cur = by_id.get(cur, {}).get("parent")
    return errs


def ascii_files(obj: dict) -> list[str]:
    """Rewrite non-ASCII components of each page's `file` in place (e.g. a
    planner that put a Japanese title into a path) so one bad path does not
    sink the whole plan. Deterministic per component, so a child directory
    stays consistent with its parent's file. Returns notes on rewrites."""
    notes = []
    for p in obj.get("pages") or []:
        f = p.get("file") if isinstance(p, dict) else None
        if not isinstance(f, str) or f.isascii():
            continue
        parts = f.split("/")
        fixed = "/".join(_ascii_component(c, i == len(parts) - 1)
                         for i, c in enumerate(parts))
        notes.append(f"page {p.get('id')}: file {f!r} -> {fixed!r}")
        p["file"] = fixed
    return notes


def _ascii_component(c: str, last: bool) -> str:
    if c.isascii():
        return c
    ext = ".md" if last and c.endswith(".md") else ""
    stem = c[:len(c) - len(ext)]
    m = re.match(r"^(\d+(?:\.\d+)*)(.*)$", stem)
    num, rest = (m.group(1), m.group(2)) if m else ("", stem)
    slug = re.sub(r"[^A-Za-z0-9]+", "-", rest).strip("-") or "Page"
    return "-".join(filter(None, [num, slug])) + ext


def apply_structure(db: sqlite3.Connection, obj: dict,
                    title_lang: str = dbm.DEFAULT_LANG) -> None:
    """Replace the page tree in the DB from a validated structure object.
    `title_lang` is the language the plan's titles are written in.
    Parents are inserted before children so the self-referencing FK holds."""
    includes = scope.saved(db)
    db.execute("DELETE FROM page_sources")
    db.execute("DELETE FROM pages")
    ordered = sorted(obj["pages"],
                     key=lambda p: str(p["id"]).count("."))
    for p in ordered:
        db.execute(
            "INSERT INTO pages(id,title,file,parent,kind,status,title_lang) "
            "VALUES(?,?,?,?,?,'pending',?)",
            (p["id"], p["title"], p["file"], p.get("parent"), p["kind"],
             title_lang),
        )
    for p in obj["pages"]:
        for src in p.get("sources", []):
            if indexer.is_test_file(src) \
                    or not scope.contains(src, includes):
                continue  # out of scope, whatever the plan says
            db.execute(
                "INSERT OR IGNORE INTO page_sources(page_id,src) VALUES(?,?)",
                (p["id"], src),
            )
    db.commit()


_OVERVIEW_TITLE = {"en": "Overview", "ja": "概要"}


def fallback_plan(db: sqlite3.Connection,
                  lang: str = dbm.DEFAULT_LANG) -> dict:
    """Deterministic structure: one section per top-level directory that
    contains code, plus index. Used when the agent plan fails twice."""
    top: dict[str, list[str]] = {}
    for (path,) in db.execute(
            "SELECT path FROM files WHERE lang NOT IN ('markdown','json',"
            "'yaml','toml','other')"):
        d = path.split("/")[0] if "/" in path else "(root)"
        top.setdefault(d, []).append(path)
    pages = [{"id": "1", "title": _OVERVIEW_TITLE.get(lang, "Overview"),
              "file": "1-Overview.md",
              "parent": None, "kind": "index", "sources": []}]
    n = 1
    for d, files in sorted(top.items()):
        n += 1
        slug = re.sub(r"[^A-Za-z0-9]+", "-", d).strip("-") or "root"
        pages.append({
            "id": str(n), "title": d, "file": f"{n}-{slug}.md",
            "parent": None, "kind": "section", "sources": files[:200],
        })
    return {"pages": pages}


class PlanError(RuntimeError):
    """The planning subagent never completed an attempt (it reported an
    error on every packet). Falling back would persist a meaningless
    directory-based plan that a later run then resumes, so the run is
    aborted instead."""


def _load_flow(db: sqlite3.Connection, key: str) -> dict | None:
    raw = dbm.get_state(db, key)
    if not raw:
        return None
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def _save_flow(db: sqlite3.Connection, key: str, flow: dict | None) -> None:
    if flow is None:
        db.execute("DELETE FROM state WHERE key=?", (key,))
        db.commit()
    else:
        dbm.set_state(db, key, json.dumps(flow, ensure_ascii=False))


def _parse_structure_text(raw: str) -> dict | None:
    """Parse a planning answer into a structure object (lenient: the
    answer may wrap the JSON in a code fence). None when unusable."""
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        try:
            obj = json.loads(m.group(0)) if m else None
        except json.JSONDecodeError:
            obj = None
    return obj if isinstance(obj, dict) else None


def plan(repo: str | Path, out_dir: str | Path, db: sqlite3.Connection,
         lang: str = dbm.DEFAULT_LANG) -> dict:
    """Produce structure.json via a planning task packet; fallback if the
    answer is unusable twice. Raises tasks.TasksPending when a packet is
    outstanding — the caller stops (exit 3) and re-invokes once the
    orchestrator has fulfilled it. On an existing wiki the planner sees
    the current tree, and pages that survive the re-plan are carried over
    (moved, kept 'done') rather than regenerated — see carryover.py. The
    summary is in obj["carryover"]."""
    out_dir = Path(out_dir)
    snap = carryover.snapshot(db)
    struct_path = out_dir / ".dwwm" / "structure.json"
    flow = _load_flow(db, "plan_flow") or \
        {"attempt": 0, "errs": [], "agent_ok": False}

    ready = tasks.ready(db, out_dir, kinds={tasks.KIND_PLAN})
    if ready:
        rec = tasks.consume(db, out_dir, ready[0]["id"])
        attempt = rec["attempt"]
        flow["attempt"] = attempt
        obj = None
        if rec["done_status"] == "error":
            errs = [f"subagent error: {rec['error'] or 'unknown error'}"]
            log = tasks.write_log(out_dir, rec["id"], False,
                                  rec["error"] or "")
        else:
            flow["agent_ok"] = True
            raw = tasks.result_text(out_dir, rec["id"])
            log = tasks.write_log(out_dir, rec["id"], True, raw or "")
            if raw is None:
                errs = ["planning packet completed without a result"]
            else:
                obj = _parse_structure_text(raw)
                if obj is None:
                    errs = ["structure answer is not valid JSON"]
                else:
                    notes = ascii_files(obj)
                    for note in notes:
                        print(f"plan: {note}")
                    errs = validate_structure(obj)
                    if not errs:
                        # Persist the artifact the packet produced.
                        struct_path.write_text(json.dumps(
                            obj, indent=2, ensure_ascii=False))
                        try:
                            apply_structure(db, obj, lang)
                        except sqlite3.Error as e:
                            errs = [f"structure apply failed: {e}"]
                            obj = None
        if obj is not None and not errs:
            _save_flow(db, "plan_flow", None)
            return _carry(db, out_dir, snap, obj)
        flow["errs"] = errs
        if attempt >= 2:
            _save_flow(db, "plan_flow", None)
            if not flow["agent_ok"]:
                raise PlanError(
                    "the planning subagent failed on every attempt; see "
                    f"{log}. No fallback plan was written.")
            # Fallback: deterministic plan (attempts completed but the
            # answers were unusable).
            obj = fallback_plan(db, lang)
            struct_path.write_text(
                json.dumps(obj, indent=2, ensure_ascii=False))
            apply_structure(db, obj, lang)
            return _carry(db, out_dir, snap, obj)
        # else: fall through and issue the retry packet below.
    else:
        live = tasks.live(db, out_dir, kinds={tasks.KIND_PLAN})
        if live:
            raise tasks.TasksPending(
                [tasks.summary(db, out_dir, live[0]["id"])])

    # Issue the next attempt's packet.
    attempt = flow["attempt"] + 1
    digest = repo_digest(repo, db)
    blob = gitutil.blob_base(repo, gitutil.head_sha(repo)) \
        or "(use repo-relative links)"
    ctx = {
        "repo": str(Path(repo).resolve()),
        "out": str(out_dir.resolve()),
        "structure_path": str(struct_path.resolve()),
        "digest": digest,
        "blob_base": blob,
        "existing_structure": carryover.describe(snap),
    }
    prompt = render_template("plan_structure.md", ctx, lang) \
        + scope_rule(db, lang)
    if attempt > 1:
        prompt += ("\n\nIMPORTANT: your previous response was not a valid "
                   "structure:\n\n"
                   + "\n".join(f"- {e}" for e in flow["errs"][:40])
                   + "\n\nFix these and return valid JSON only.")
    # Remove any stale structure.json so an old file is never mistaken
    # for this attempt's output.
    struct_path.unlink(missing_ok=True)
    print(f"plan: task packet plan-a{attempt} issued "
          "(waiting for a subagent) ...", flush=True)
    flow["attempt"] = attempt
    _save_flow(db, "plan_flow", flow)
    pkt = tasks.issue(db, out_dir, task_id=f"plan-a{attempt}",
                      kind=tasks.KIND_PLAN, prompt=prompt,
                      title="plan the wiki structure", attempt=attempt)
    raise tasks.TasksPending([pkt])


def _carry(db: sqlite3.Connection, out_dir: Path, snap: dict,
           obj: dict) -> dict:
    summary = carryover.carry_over(db, out_dir, snap)
    if snap["pages"]:
        print(carryover.format_summary(summary))
    obj["carryover"] = summary
    return obj


_INDEX_TEXT = {
    "en": {"heading": "# Wiki: `{title}`",
           "intro": "Generated by deepwiki-with-muse from `{title}`{at}. "
                    "Renders on GitHub (Mermaid diagrams included).",
           "topics": "## Topics"},
    "ja": {"heading": "# Wiki: `{title}`",
           "intro": "deepwiki-with-muse により `{title}`{at} から生成。"
                    "GitHub 上でそのまま表示できます（Mermaid 図を含む）。",
           "topics": "## トピック"},
}


def render_index(db: sqlite3.Connection, out_dir: str | Path,
                 title: str, sha: str | None = None,
                 lang: str = dbm.DEFAULT_LANG) -> Path:
    """Write <OUT>/README.md — the numbered topic index (deterministic)."""
    pages = {p["id"]: p for p in
             (dict(zip(("id", "title", "file", "parent", "kind"), r))
              for r in db.execute(
                  "SELECT id,title,file,parent,kind FROM pages"))}
    children: dict[str | None, list[str]] = {}
    for p in pages.values():
        children.setdefault(p["parent"], []).append(p["id"])

    def sort_key(pid: str):
        return [int(x) for x in pid.split(".")]

    at = f" @ `{sha[:9]}`" if sha else ""
    t = _INDEX_TEXT.get(lang, _INDEX_TEXT[dbm.DEFAULT_LANG])
    lines = [t["heading"].format(title=title), "",
             t["intro"].format(title=title, at=at), "",
             t["topics"], ""]

    def emit(pid: str, depth: int) -> None:
        p = pages[pid]
        lines.append(f"{'  ' * depth}- [{pid} {p['title']}]({p['file']})")
        for c in sorted(children.get(pid, []), key=sort_key):
            emit(c, depth + 1)

    for pid in sorted(children.get(None, []), key=sort_key):
        emit(pid, 0)

    readme = Path(out_dir) / "README.md"
    readme.write_text("\n".join(lines) + "\n")
    return readme
