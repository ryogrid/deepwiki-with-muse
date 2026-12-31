"""Repository indexer: walk the target repo, hash/classify files, and build
the dependency edge set (Go-aware; other languages contribute no edges —
incremental update falls back to direct file→page mapping for them)."""

import hashlib
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

from . import gitutil, scope

LANG_BY_EXT = {
    ".go": "go", ".py": "python", ".pyi": "python",
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript",
    ".ts": "typescript", ".tsx": "typescript",
    ".rs": "rust", ".c": "c", ".h": "c", ".cc": "cpp", ".cpp": "cpp",
    ".hpp": "cpp", ".java": "java", ".kt": "kotlin", ".rb": "ruby",
    ".md": "markdown", ".sh": "shell", ".bash": "shell", ".zsh": "shell",
    ".sql": "sql", ".y": "yacc", ".l": "lex",
    ".yaml": "yaml", ".yml": "yaml", ".json": "json", ".toml": "toml",
}

DEFAULT_EXCLUDE_DIRS = {
    ".git", ".hg", ".svn", "venv", ".venv", "node_modules", "__pycache__",
    "dist", "build", "target", "vendor", "third_party", "third-party",
    ".mypy_cache", ".pytest_cache", ".tox", ".idea", ".vscode",
}

# Test files are never documented: agents are not pointed at them and they
# neither appear in the index nor count as changes.
TEST_FILE_SUFFIXES = ("_test.go",)


def is_test_file(path: str | Path) -> bool:
    return Path(path).name.endswith(TEST_FILE_SUFFIXES)


# Don't hash contents above this size — record metadata only (docs of these
# files are never page sources anyway).
HASH_LIMIT = 512 * 1024

# Cap per-package dep fan-out: packages larger than this link to their single
# largest file instead of every file, keeping `deps` small.
PKG_FANOUT_CAP = 40


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _count_lines(path: Path) -> int:
    try:
        with open(path, "rb") as f:
            return sum(chunk.count(b"\n") for chunk in
                       iter(lambda: f.read(1 << 20), b""))
    except OSError:
        return 0


def is_excluded(rel: Path, out_dir: Path | None, extra: set[str]) -> bool:
    parts = rel.parts
    if any(p in DEFAULT_EXCLUDE_DIRS or p in extra for p in parts):
        return True
    if out_dir is not None:
        try:
            if str(rel) == str(out_dir) or str(rel).startswith(str(out_dir) + os.sep):
                return True
        except (TypeError, ValueError):
            pass
    if ".dwwm" in parts:
        return True
    if is_test_file(rel):
        return True
    return False


def scan(repo: str | Path, db: sqlite3.Connection,
         out_dir: str | Path | None = None,
         excludes: set[str] | None = None,
         includes: list[str] | None = None) -> dict:
    """Walk `repo`, upsert file rows, prune vanished files, extract deps.

    `out_dir`, if it lives inside the repo, is excluded from indexing.
    `includes` (see scope.normalize) limits the index to those paths and is
    saved for later scans; None reuses the saved scope. A new scope naming a
    path without any indexable file raises scope.ScopeError and changes
    nothing.
    """
    repo = Path(repo).resolve()
    extra = set(excludes or set())
    new_scope = includes is not None
    if includes is None:
        includes = scope.saved(db)

    out_rel = None
    if out_dir is not None:
        out_abs = Path(out_dir).resolve()
        try:
            out_rel = out_abs.relative_to(repo)
        except ValueError:
            out_rel = None

    seen: set[str] = set()
    n_files = 0
    for root, dirs, files in os.walk(repo):
        rel_root = Path(root).relative_to(repo)
        dirs[:] = sorted(
            d for d in dirs
            if not is_excluded(rel_root / d, out_rel, extra)
        )
        for name in sorted(files):
            rel = rel_root / name
            if is_excluded(rel, out_rel, extra) \
                    or not scope.contains(rel, includes):
                continue
            fpath = Path(root) / name
            try:
                st = fpath.stat()
            except OSError:
                continue
            if not fpath.is_file() or fpath.is_symlink():
                continue
            rel_str = rel.as_posix()
            seen.add(rel_str)
            big = st.st_size > HASH_LIMIT
            digest = "bigfile" if big else _sha256(fpath)
            db.execute(
                "INSERT INTO files(path,lang,sha256,bytes,lines) "
                "VALUES(?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET "
                "lang=excluded.lang, sha256=excluded.sha256, "
                "bytes=excluded.bytes, lines=excluded.lines",
                (rel_str, LANG_BY_EXT.get(fpath.suffix.lower(), "other"),
                 digest, st.st_size,
                 0 if big else _count_lines(fpath)),
            )
            n_files += 1

    unmatched = [i for i in includes
                 if not any(scope.contains(p, [i]) for p in seen)]
    if unmatched:
        msg = "no indexable file under --include " + ", ".join(unmatched)
        if new_scope:
            db.rollback()
            raise scope.ScopeError(msg)
        print(f"warning: {msg}", file=sys.stderr)

    # Prune files that no longer exist in the (possibly pinned) tree.
    # page_sources rows are kept: they are the page→source coverage map — a
    # file absent from this scan may return in a later commit, and its page
    # should be re-dirtied then. Staleness is handled by verify/update.
    stale = [r[0] for r in db.execute("SELECT path FROM files")
             if r[0] not in seen]
    for path in stale:
        db.execute("DELETE FROM files WHERE path=?", (path,))
        db.execute("DELETE FROM deps WHERE src=? OR dst=?", (path, path))

    # Test files may linger in page_sources from wikis generated before they
    # were excluded; drop them so they are never offered to an agent.
    for (src,) in db.execute("SELECT DISTINCT src FROM page_sources").fetchall():
        if is_test_file(src):
            db.execute("DELETE FROM page_sources WHERE src=?", (src,))

    extract_go_deps(repo, db)
    sha = gitutil.head_sha(repo) or "nogit"
    from .db import set_state
    set_state(db, "last_scanned_sha", sha)
    set_state(db, "excludes", json.dumps(sorted(extra)))
    if new_scope:
        set_state(db, scope.STATE_KEY, json.dumps(includes))
    db.commit()
    return {"files": n_files, "pruned": len(stale), "sha": sha}


# --- Go dependency extraction ------------------------------------------------

_GO_IMPORT = re.compile(
    r'import\s*\((.*?)\)|import\s+(?:[\w.]+\s+)?"([^"]+)"', re.DOTALL)
_GO_QUOTED = re.compile(r'"([^"]+)"')


def go_imports(source: str) -> list[str]:
    """Return import path strings from Go source text (block + single forms),
    in source order. Regex-based heuristic — can match `import` inside
    comments or string literals; acceptable noise for dependency tracking."""
    paths: list[str] = []
    for m in _GO_IMPORT.finditer(source):
        if m.group(1) is not None:
            paths.extend(_GO_QUOTED.findall(m.group(1)))
        else:
            paths.append(m.group(2))
    # De-dup preserving order.
    return list(dict.fromkeys(paths))


def go_module_path(repo: Path) -> str | None:
    gomod = repo / "go.mod"
    if not gomod.is_file():
        return None
    for line in gomod.read_text(errors="replace").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "module":
            return parts[1]
    return None


def extract_go_deps(repo: Path, db: sqlite3.Connection) -> None:
    """Rebuild `deps` for Go files: file -> every file in the imported
    in-module package (capped per package). Non-module imports are ignored."""
    module = go_module_path(repo)
    if not module:
        return

    # package dir -> files
    pkg_files: dict[str, list[str]] = {}
    go_files = [r[0] for r in db.execute(
        "SELECT path FROM files WHERE lang='go'")]
    for rel in go_files:
        pkg_files.setdefault(str(Path(rel).parent), []).append(rel)

    db.execute("DELETE FROM deps")
    prefix = module + "/"
    for rel in go_files:
        fpath = repo / rel
        try:
            text = fpath.read_text(errors="replace")
        except OSError:
            continue
        for imp in go_imports(text):
            # Module-root import ("example.com/x") maps to repo-root files.
            if imp == module:
                pkg_dir = "."
            elif imp.startswith(prefix):
                pkg_dir = imp[len(prefix):]
            else:
                continue
            targets = pkg_files.get(pkg_dir)
            if not targets:
                continue
            if len(targets) > PKG_FANOUT_CAP:
                # Link only to the largest file of huge packages.
                sizes = {
                    r[0]: r[1] for r in db.execute(
                        "SELECT path,bytes FROM files WHERE path IN (%s)"
                        % ",".join("?" * len(targets)), targets)
                }
                targets = [max(sizes, key=sizes.get)]
            for dst in targets:
                if dst != rel:
                    db.execute(
                        "INSERT OR IGNORE INTO deps(src,dst) VALUES(?,?)",
                        (rel, dst))


def reverse_deps(db: sqlite3.Connection, seeds: set[str],
                 depth: int) -> set[str]:
    """Files that (transitively, up to `depth`) import any seed file —
    i.e. files whose documentation may be stale when seeds change."""
    result: set[str] = set()
    frontier = set(seeds)
    for _ in range(max(depth, 0)):
        if not frontier:
            break
        rows = db.execute(
            "SELECT DISTINCT src FROM deps WHERE dst IN (%s)"
            % ",".join("?" * len(frontier)), list(frontier)).fetchall()
        nxt = {r[0] for r in rows} - result - seeds
        result |= nxt
        frontier = nxt
    return result
