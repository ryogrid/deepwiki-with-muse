"""Mechanical verification of a generated wiki tree. Checks structure —
links, mermaid fences, coverage — not prose accuracy."""

import re
import sqlite3
from pathlib import Path

from . import db as dbm
from . import mermaid, scope
from .generator import is_wiki_url_link


def _check_file(path: Path, out_dir: Path, repo_root: Path | None,
                known_files: set[str], problems: list[str],
                wiki_rels=frozenset()) -> None:
    text = path.read_text(errors="replace")
    lines = text.splitlines()
    if not lines or not lines[0].startswith("# "):
        problems.append(f"{path.name}: missing '# <Title>' first line")
    fences = [l for l in lines if l.strip().startswith("```")]
    if len(fences) % 2:
        problems.append(f"{path.name}: unbalanced code fences")

    # Links inside <details> are SOURCE links (repo-relative or GitHub blob
    # URLs); everything else must resolve relative to the page file.
    details_blocks = re.findall(r"<details>(.*?)</details>", text, re.DOTALL)
    body = re.sub(r"<details>.*?</details>", "", text, flags=re.DOTALL)

    for m in re.finditer(r"\[[^\]]*\]\(([^)]+)\)", body):
        target = m.group(1).split("#", 1)[0]
        if is_wiki_url_link(target, wiki_rels):
            problems.append(f"{path.name}: link to wiki page {target!r} "
                            f"must be a relative path, not a URL")
            continue
        if not target or target.startswith(("http://", "https://",
                                            "mailto:", "#", "file:")):
            continue
        if not (path.parent / target).resolve().exists():
            problems.append(f"{path.name}: broken link {target!r}")

    for block in details_blocks:
        for m in re.finditer(r"\[[^\]]*\]\(([^)]+)\)", block):
            target = m.group(1).split("#", 1)[0]
            if not target or target.startswith(("http://", "https://")):
                continue
            # Union semantics like check 3: the live repo OR the pinned
            # scan's `files` table both count as "source exists".
            if not ((repo_root is not None
                     and (repo_root / target).exists())
                    or target in known_files):
                problems.append(
                    f"{path.name}: source link {target!r} not in repo")


def verify(out_dir: str | Path, db: sqlite3.Connection) -> list[str]:
    """Return a list of problems (empty = clean)."""
    out_dir = Path(out_dir)
    problems: list[str] = []
    repo_root = dbm.get_state(db, "repo_root")
    repo_root = Path(repo_root) if repo_root else None

    pages = dbm.all_pages(db)
    if not pages:
        problems.append("no pages recorded in wiki.db — nothing generated?")
    known_files = {r[0] for r in db.execute("SELECT path FROM files")}

    wiki_rels = frozenset({p["file"] for p in pages} | {"README.md"})

    # 1. Planned pages exist and are valid markdown.
    for p in pages:
        f = out_dir / p["file"]
        if p["status"] != "done":
            problems.append(f"{p['id']}: status={p['status']}")
        if not f.is_file():
            problems.append(f"{p['id']}: missing file {p['file']}")
            continue
        _check_file(f, out_dir, repo_root, known_files, problems,
                    wiki_rels)

    # 2. README index exists and mentions every page file.
    readme = out_dir / "README.md"
    if readme.is_file():
        idx = readme.read_text(errors="replace")
        for p in pages:
            if f"]({p['file']})" not in idx:
                problems.append(f"index missing link to {p['file']}")
    else:
        problems.append("README.md index missing")

    # 3. No page covers a deleted/absent source file. A source is legit when
    # it exists in the live repo OR was indexed at the pinned scan — the
    # `files` table reflects the pinned worktree, so unioning the two avoids
    # false positives for files deleted after the pinned commit.
    for pid, src in db.execute("SELECT page_id, src FROM page_sources"):
        exists = (repo_root is not None and (repo_root / src).exists()) \
            or db.execute("SELECT 1 FROM files WHERE path=?",
                          (src,)).fetchone() is not None
        if not exists:
            problems.append(f"page {pid}: source file {src} missing from repo")

    # 3b. A wiki with a source scope names no file outside it.
    includes = scope.saved(db)
    for p in pages:
        f = out_dir / p["file"]
        if includes and f.is_file():
            problems += [f"{p['id']}: {e}" for e in scope.page_errors(
                f.read_text(errors="replace"), includes, repo_root)]

    # 4. Leaf/section pages carry diagrams.
    for p in pages:
        if p["kind"] in ("section", "leaf") and (out_dir / p["file"]).is_file():
            if "```mermaid" not in (out_dir / p["file"]).read_text(
                    errors="replace"):
                problems.append(f"{p['id']}: no mermaid diagram")

    # 5. Real mermaid parse (same engine GitHub uses) when the vendored
    #    node checker is installed; silently skipped otherwise.
    md_files = [f.resolve() for f in out_dir.rglob("*.md")
                if ".dwwm" not in f.parts]
    out_resolved = out_dir.resolve()
    for e in mermaid.check_files(md_files):
        rel = Path(e["file"]).relative_to(out_resolved) if e["file"] else "?"
        problems.append(f"{rel}:{e['line']}: mermaid parse error — "
                        f"{e['error'][:160]}")

    return problems
