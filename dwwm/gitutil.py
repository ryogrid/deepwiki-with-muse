"""Thin git helpers. All functions degrade gracefully (return sentinels,
never raise) so non-git or history-rewritten repos fall back to full runs."""

import re
import shutil
import subprocess
from pathlib import Path


def _git(repo: str | Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, timeout=60,
    )


def _git_long(repo: str | Path, *args: str) -> subprocess.CompletedProcess:
    """For operations that may take a while (e.g. worktree checkout of a
    large tree)."""
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, timeout=600,
    )


def add_worktree(repo: str | Path, path: str | Path, sha: str) -> bool:
    """Create a detached worktree of `repo` at `sha` under `path`.
    Returns True on success; False on any git failure."""
    try:
        r = _git_long(repo, "worktree", "add", "--detach", "--force",
                      str(path), sha)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def remove_worktree(repo: str | Path, path: str | Path) -> None:
    """Remove a worktree (force), prune stale registrations, and delete any
    leftover directory. The path is ours (`<out>/.dwwm/worktree`), so an
    unregistered leftover — e.g. git forgot it after a crash — is safe to
    rmtree; otherwise `worktree add` would fail on every subsequent run.
    Best-effort: never raises."""
    try:
        _git_long(repo, "worktree", "remove", "--force", str(path))
        _git(repo, "worktree", "prune")
    except (OSError, subprocess.TimeoutExpired):
        pass
    p = Path(path)
    if p.exists():
        shutil.rmtree(p, ignore_errors=True)


def resolve_rev(repo: str | Path, spec: str) -> str | None:
    """Resolve a revision spec (sha, branch, tag) to a commit SHA.
    Returns None when it does not resolve to a commit."""
    try:
        r = _git(repo, "rev-parse", "--verify", f"{spec}^{{commit}}")
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = r.stdout.strip()
    return out if r.returncode == 0 and len(out) == 40 else None


def head_sha(repo: str | Path) -> str | None:
    try:
        r = _git(repo, "rev-parse", "HEAD")
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def commit_exists(repo: str | Path, sha: str) -> bool:
    """True if `sha` (full or abbreviated) names a commit in `repo`."""
    if not sha:
        return False
    try:
        r = _git(repo, "cat-file", "-e", f"{sha}^{{commit}}")
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def is_ancestor(repo: str | Path, sha: str) -> bool:
    """True if `sha` exists and is an ancestor of HEAD (history intact)."""
    if not sha:
        return False
    try:
        r = _git(repo, "merge-base", "--is-ancestor", sha, "HEAD")
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def changed_files(repo: str | Path, old_sha: str, new_sha: str = "HEAD") -> dict:
    """Files changed between two commits.

    Returns {'modified': [...], 'added': [...], 'deleted': [...]} with
    repo-relative paths. On any git failure returns None (caller falls back
    to a full run).
    """
    try:
        r = _git(repo, "diff", "--name-status", f"{old_sha}..{new_sha}")
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    out = {"modified": [], "added": [], "deleted": []}
    for line in r.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        status, paths = parts[0], parts[1:]
        code = status[0]
        if code == "R" and len(paths) == 2:  # rename: delete old, add new
            out["deleted"].append(paths[0])
            out["added"].append(paths[1])
        elif code == "D":
            out["deleted"].append(paths[0])
        elif code == "A":
            out["added"].append(paths[0])
        else:  # M, T, C, ...
            out["modified"].append(paths[0])
    return out


def worktree_changes(repo: str | Path) -> list[str]:
    """Tracked files with uncommitted modifications (diff HEAD)."""
    try:
        r = _git(repo, "diff", "--name-only", "HEAD")
    except (OSError, subprocess.TimeoutExpired):
        return []
    if r.returncode != 0:
        return []
    return [line for line in r.stdout.splitlines() if line.strip()]


def untracked_files(repo: str | Path) -> list[str]:
    try:
        r = _git(repo, "ls-files", "--others", "--exclude-standard")
    except (OSError, subprocess.TimeoutExpired):
        return []
    if r.returncode != 0:
        return []
    return [line for line in r.stdout.splitlines() if line.strip()]


_URL_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_URL_SCP = re.compile(r"^[\w.+-]+@[\w.-]+:")  # git@github.com:owner/repo


def looks_like_url(value: str) -> bool:
    """True when a --repo argument is a clone URL rather than a local
    path: any scheme:// URL (https, ssh, git, file, ...) or the scp-style
    git@host:path form."""
    return bool(_URL_SCHEME.match(value) or _URL_SCP.match(value))


def url_repo_name(url: str) -> str | None:
    """The repository name a clone URL points at ('repo' for
    https://github.com/owner/repo[.git]) — used as the wiki's title where
    a local path's directory name served before."""
    m = _GITHUB_HTTPS.match(url) or _GITHUB_SSH.match(url)
    if m:
        return m.group(2)
    tail = url.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return tail[:-4] if tail.endswith(".git") else tail or None


def ensure_clone(url: str, dest: str | Path) -> str | None:
    """Make `dest` a working clone of `url`. Returns None on success,
    else an error message naming the URL.

    Absent: plain `git clone`. Present (a git checkout from an earlier
    run): `git fetch` and move the checkout to the remote's current HEAD,
    so "HEAD at command start" means the same thing it does for a local
    repo. The pipeline itself only ever reads the clone through a pinned
    worktree, exactly as with a local path."""
    dest = Path(dest)
    try:
        if (dest / ".git").exists():
            r = _git_long(dest, "fetch", "--prune", "origin")
            if r.returncode != 0:
                return (f"could not fetch {url!r} into existing clone "
                        f"{dest}: {r.stderr.strip()[:200]}")
            sha = resolve_rev(dest, "origin/HEAD")
            if sha:
                r = _git_long(dest, "checkout", "-f", sha)
                if r.returncode != 0:
                    return (f"could not check out {sha[:9]} in clone "
                            f"{dest} of {url!r}: "
                            f"{r.stderr.strip()[:200]}")
            return None
        dest.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(
            ["git", "clone", url, str(dest)],
            capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            return (f"could not clone {url!r}: "
                    f"{r.stderr.strip()[:300]}")
        return None
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"could not clone {url!r}: {e}"


def remote_url(repo: str | Path) -> str | None:
    try:
        r = _git(repo, "remote", "get-url", "origin")
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


_GITHUB_SSH = re.compile(r"^git@github\.com:([^/]+)/(.+?)(\.git)?$")
_GITHUB_HTTPS = re.compile(r"^https?://github\.com/([^/]+)/(.+?)(\.git)?/?$")


def blob_base(repo: str | Path, sha: str | None = None) -> str | None:
    """Return 'https://github.com/<owner>/<repo>/blob/<sha>' if origin is a
    GitHub URL, else None (pages then use repo-relative links)."""
    url = remote_url(repo)
    if not url:
        return None
    m = _GITHUB_HTTPS.match(url) or _GITHUB_SSH.match(url)
    if not m:
        return None
    owner, name = m.group(1), m.group(2)
    ref = sha or head_sha(repo) or "HEAD"
    return f"https://github.com/{owner}/{name}/blob/{ref}"
