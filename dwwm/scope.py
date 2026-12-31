"""Source scope (`--include`): limit a wiki to some paths of the repository.

The scope is a list of repo-relative files/directories kept in the wiki
state, so every later command — `update` above all — stays inside it. An
empty scope means the whole repository. Excludes still apply inside it."""

import json
import posixpath
import re
import sqlite3
from pathlib import Path
from urllib.parse import unquote

from . import db as dbm, gitutil

STATE_KEY = "includes"


class ScopeError(ValueError):
    """An --include value that cannot be used."""


def normalize(values: list[str]) -> list[str]:
    """Canonical scope of raw --include values: `./src/` -> `src`, sorted,
    without duplicates. The repository root (`.`) yields the empty scope."""
    paths = set()
    for v in values:
        p = posixpath.normpath(v) if v.strip() else ""
        if not p or p.startswith("/") or p.split("/")[0] == "..":
            raise ScopeError(f"--include {v!r} must be a path inside the "
                             "repository, relative to its root")
        paths.add(p)
    return [] if "." in paths else sorted(paths)


def contains(path: str | Path, includes: list[str]) -> bool:
    """True when `path` is one of the `includes` or lies under one."""
    if not includes:
        return True
    p = Path(path).as_posix()
    return any(p == i or p.startswith(i + "/") for i in includes)


def saved(db: sqlite3.Connection) -> list[str]:
    return json.loads(dbm.get_state(db, STATE_KEY) or "[]")


def _links_outside(text: str, includes: list[str],
                   web_base: str | None) -> list[str]:
    named = []
    details = "".join(re.findall(r"<details>(.*?)</details>", text,
                                 re.DOTALL))
    for link in re.findall(r"\[[^\]]*\]\(\s*([^)\s][^)]*)\)", details):
        link = link.split()[0]
        m = re.search(r"/blob/[^/]+/(.+)", link)
        if m or not re.match(r"https?://|mailto:|#", link):
            named.append(m.group(1) if m else link)
    if web_base:
        named += re.findall(
            re.escape(web_base) + r"/(?:blob|tree|raw)/[^/\s)\"']+/"
            r"([^\s)\"'<>`]+)", text)
    paths = {unquote(re.split(r"[#?]", p)[0]).rstrip("/.,;:*")
             for p in named}
    return sorted(p for p in paths if p and not contains(p, includes))


def page_errors(text: str, includes: list[str],
                repo: str | Path | None) -> list[str]:
    """Problems of a page that names repository files outside the scope: an
    entry of its <details> source block, or a GitHub link into `repo`."""
    if not includes:
        return []
    base = gitutil.blob_base(repo) if repo else None
    web_base = base.rsplit("/blob/", 1)[0] if base else None
    return [f"{p!r} is outside the wiki's source scope (--include)"
            for p in _links_outside(text, includes, web_base)]


def apply_change(db: sqlite3.Connection, out_dir: str | Path,
                 includes: list[str]) -> list[str]:
    """Fit an existing wiki to a scope just given: queue the pages that draw
    on files outside it for regeneration and forget those sources. Returns
    the queued page ids."""
    hit = set()
    for pid, src in db.execute(
            "SELECT page_id, src FROM page_sources").fetchall():
        if not contains(unquote(src), includes):
            hit.add(pid)
            db.execute("DELETE FROM page_sources WHERE page_id=? AND src=?",
                       (pid, src))
    repo = dbm.get_state(db, "repo_root")
    for pid, f in db.execute("SELECT id, file FROM pages").fetchall():
        path = Path(out_dir) / f
        if path.is_file() and page_errors(
                path.read_text(errors="replace"), includes, repo):
            hit.add(pid)
    for pid in hit:
        db.execute("UPDATE pages SET status='pending', attempts=0 "
                   "WHERE id=?", (pid,))
    db.commit()
    return sorted(hit)
