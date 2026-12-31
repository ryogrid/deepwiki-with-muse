"""dwwm command line: scan | plan | generate | update | verify | run |
tasks"""

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

from . import db as dbm, generator, gitutil, indexer, mermaid, \
    planner, scope, tasks, updater, verify


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--repo", required=True,
                   help="target git repository: a local path, or a git "
                        "clone URL (e.g. https://github.com/owner/repo or "
                        "git@github.com:owner/repo), cloned into "
                        "OUT/.dwwm/src-clone")
    p.add_argument("--out", required=True, help="wiki output directory")
    p.add_argument("--exclude", action="append", default=[],
                   help="extra directory names to exclude from indexing")
    p.add_argument("--at", default=None, metavar="SHA",
                   help="pin the source tree to this commit via a detached "
                        "git worktree (default: HEAD at command start)")
    p.add_argument("--lang", default=None, choices=sorted(planner.LANG_NAMES),
                   help="wiki language (default: the wiki's current "
                        "language, else en). File names stay English. "
                        "Switching an existing wiki translates its pages")


def _include_arg(p: argparse.ArgumentParser) -> None:
    p.add_argument("--include", action="append", default=None,
                   metavar="PATH",
                   help="limit the wiki to this file or directory, relative "
                        "to the repository root (repeatable). Remembered: "
                        "later commands keep the scope. `--include .` goes "
                        "back to the whole repository")


def _close_store(db) -> None:
    """Close the state store at a command's teardown boundary. Closing
    rewrites the wiki.db.b64 sidecar; a failure there (e.g. a read-only
    checkout) must not mask the command's own result — least of all
    the exit-3 tasks-pending contract, whose JSON is already printed —
    so it degrades to a stderr warning and the exit code stands."""
    try:
        db.close()
    except Exception as e:
        print(f"warning: could not save the wiki state sidecar "
              f"({dbm.SIDECAR_FILE}): {e}", file=sys.stderr)


def _scan(repo: Path, out: Path, db, args) -> dict:
    """Index `repo` for a command that takes --include, and queue the pages
    of an existing wiki that a scope given there leaves outside."""
    res = indexer.scan(repo, db, out_dir=out, excludes=set(args.exclude),
                       includes=args.include)
    if args.include is not None:
        queued = scope.apply_change(db, out, args.include)
        if queued:
            print(f"scope: {len(queued)} page(s) name files outside "
                  "--include -> pending")
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="dwwm",
        description="Generate a GitHub-renderable wiki for a git "
                    "repository. Agent work is exchanged as task packets "
                    "(see `dwwm tasks`): the driver stops with exit "
                    "code 3 while packets are pending.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("scan", help="index the repository into the state DB")
    _common(p)
    _include_arg(p)

    p = sub.add_parser("plan", help="produce the page tree (structure.json)")
    _common(p)

    p = sub.add_parser("generate", help="generate wiki pages (task packets)")
    _common(p)
    p.add_argument("--max-pages", type=int, default=planner.MAX_PAGES_DEFAULT,
                   help="breadth-first cap on pages generated (0 = unlimited)")
    p.add_argument("--reset", action="store_true",
                   help="mark every page pending first — regenerate the "
                        "whole tree on the existing plan (e.g. after prompt "
                        "changes)")
    p.add_argument("--dry-run", action="store_true")

    p = sub.add_parser("update", help="incremental update since last run")
    _common(p)
    p.add_argument("--dep-depth", type=int, default=1,
                   help="reverse-dependency expansion depth (Go only)")
    p.add_argument("--full", action="store_true",
                   help="force full re-plan + regeneration")
    p.add_argument("--rewrite", action="store_true",
                   help="rewrite each selected page in full instead of "
                        "patching it in place (default: targeted edits, "
                        "far fewer output tokens)")

    p = sub.add_parser("verify", help="check generated wiki consistency")
    _common(p)

    p = sub.add_parser("run", help="full pipeline: scan+plan+generate+verify")
    _common(p)
    _include_arg(p)
    p.add_argument("--max-pages", type=int, default=planner.MAX_PAGES_DEFAULT,
                   help="breadth-first cap on pages generated (0 = unlimited)")
    p.add_argument("--dry-run", action="store_true")

    p = sub.add_parser("mermaid-check",
                       help="parse-check mermaid blocks with the real "
                            "mermaid engine (needs `make mermaid-setup`)")
    p.add_argument("paths", nargs="*", default=[],
                   help="markdown files or directories; .dwwm dirs are "
                        "skipped (default: ./sample)")

    p = sub.add_parser("tasks",
                       help="list pending task packets as JSON (for the "
                            "orchestrator driving this tool)")
    p.add_argument("--out", required=True, help="wiki output directory")
    p.add_argument("--clear-stale", action="store_true",
                   help="abandon every unconsumed packet and the flow "
                        "state referring to it, so the next command "
                        "issues those tasks fresh")

    args = ap.parse_args(argv)

    if args.cmd == "mermaid-check":
        return _mermaid_check(args.paths)

    if args.cmd == "tasks":
        out = Path(args.out).resolve()
        db = dbm.open_db(out)
        try:
            if args.clear_stale:
                n = tasks.clear_unconsumed(db, out)
                print(json.dumps({"cleared": n}))
            else:
                print(json.dumps(
                    {"tasks": tasks.pending_summaries(db, out)}, indent=2))
        finally:
            _close_store(db)
        return 0

    dry = getattr(args, "dry_run", False)
    include = getattr(args, "include", None)
    if include is not None:
        try:
            include = args.include = scope.normalize(include)
        except scope.ScopeError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2

    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    db = dbm.open_db(out)
    # --repo may be a clone URL: materialize it under OUT/.dwwm/src-clone
    # and treat the clone exactly like a local path from here on.
    repo_label = None
    if gitutil.looks_like_url(args.repo):
        clone = out / dbm.STATE_DIR / "src-clone"
        err = gitutil.ensure_clone(args.repo, clone)
        if err:
            print(f"error: {err}", file=sys.stderr)
            db.close()
            return 2
        repo = clone
        repo_label = gitutil.url_repo_name(args.repo)
    else:
        repo = Path(args.repo).resolve()
    repo_label = repo_label or repo.name
    dbm.set_state(db, "repo_root", str(repo))
    dbm.set_state(db, "repo_label", repo_label)
    # Sticky language: omitting --lang keeps the wiki's language rather
    # than silently translating it back to English.
    lang = args.lang or dbm.get_state(db, "lang") or dbm.DEFAULT_LANG
    if lang not in planner.LANG_NAMES:
        # Never silently switch (and re-translate) the whole wiki.
        print(f"error: recorded wiki language {lang!r} is not supported "
              f"(choices: {', '.join(sorted(planner.LANG_NAMES))}); "
              "pass --lang explicitly", file=sys.stderr)
        db.close()
        return 2

    # Commands that may issue task packets.
    task_cmds = {"plan", "generate", "update", "run"}

    # Pin the source tree: every repo access during the command goes through
    # a detached worktree at the target commit, so the wiki reflects one
    # consistent snapshot even when the live repo keeps moving (e.g. an
    # autonomous commit loop running concurrently). Subagents read the
    # worktree (packet prompts name its path); `repo_root` keeps pointing
    # at the real repo. When the command stops with packets pending
    # (exit 3) the worktree is KEPT — the packets point into it — and the
    # next invocation's pin replaces it as usual.
    work_repo = repo
    worktree_path = out / dbm.STATE_DIR / "worktree"
    pinned_sha = None
    # A command resuming its packet loop (a flow state row or an
    # unconsumed packet survives from the previous invocation) re-pins at
    # the SAME commit it started from, so the whole multi-invocation run
    # documents one snapshot even if the live repo moved meanwhile.
    resuming = any(dbm.get_state(db, k) for k in
                   ("plan_flow", "gen_flow", "triage_flow", "run_flow",
                    "update_flow")) or bool(tasks.pending_summaries(db, out))
    if include is not None and include != scope.saved(db) and not dry:
        # Only a new `run` can change the scope of an existing wiki: it
        # re-plans the page tree and queues the pages left outside.
        err = None
        if resuming:
            err = ("a command is still in progress with another --include "
                   "scope; finish it, or drop it with `dwwm tasks "
                   "--clear-stale`")
        elif args.cmd == "scan" and dbm.all_pages(db):
            err = "use `run --include` to change the scope of an existing wiki"
        if err:
            print(f"error: {err}", file=sys.stderr)
            db.close()
            return 2
    if args.cmd in {"scan", "plan", "generate", "update", "run"} \
            and not getattr(args, "dry_run", False):
        if args.at:
            sha = gitutil.resolve_rev(repo, args.at)
            if not sha:
                print(f"error: --at {args.at!r} does not resolve to a "
                      "commit", file=sys.stderr)
                db.close()
                return 2
        elif resuming and dbm.get_state(db, "pinned_sha"):
            sha = dbm.get_state(db, "pinned_sha")
        else:
            sha = gitutil.head_sha(repo)
        if sha:
            gitutil.remove_worktree(repo, worktree_path)  # drop stale
            if gitutil.add_worktree(repo, worktree_path, sha):
                work_repo, pinned_sha = worktree_path, sha
                dbm.set_state(db, "pinned_sha", sha)
                print(f"worktree: pinned at {sha[:9]} -> {worktree_path}")
            else:
                print("warning: could not create pinned worktree; "
                      "generating against the live tree", file=sys.stderr)

    if args.cmd in task_cmds and not getattr(args, "dry_run", False):
        dbm.set_state(db, "lang", lang)

    t0 = time.time()
    rc = 0
    keep_worktree = False
    gen_sha = pinned_sha or gitutil.head_sha(repo)

    try:
        if args.cmd == "scan":
            res = _scan(work_repo, out, db, args)
            print(json.dumps(res, indent=2))

        elif args.cmd == "plan":
            obj = planner.plan(work_repo, out, db, lang=lang)
            n = len(obj.get("pages", []))
            print(f"structure: {n} pages -> {out}/.dwwm/structure.json")

        elif args.cmd in ("generate", "run"):
            gen_db = db
            if args.cmd == "run":
                existing = db.execute(
                    "SELECT 1 FROM pages LIMIT 1").fetchone() is not None
                run_flow = planner._load_flow(db, "run_flow") or {}
                if dry:
                    # Dry-run is free of packets: preview the existing
                    # plan, or a deterministic fallback on a fresh OUT,
                    # instead of a planning packet (which moves files).
                    if include is not None:
                        # Previewing a scope must not save it.
                        gen_db = sqlite3.connect(":memory:")
                        db.backup(gen_db)
                    res = _scan(work_repo, out, gen_db, args)
                    print(f"scan: {res['files']} files @ {res['sha'][:12]}")
                    if not existing:
                        planner.apply_structure(
                            gen_db, planner.fallback_plan(gen_db, lang),
                            lang)
                        print("plan: fallback (dry-run, no task packet)")
                elif run_flow.get("stage") != "generate":
                    if not run_flow:
                        # First entry of this run: scan and persist the
                        # change set BEFORE planning — a re-entry after
                        # a packet stop (exit 3) rescans nothing, so the
                        # evidence must live in the state table.
                        before = updater._files_snapshot(db)
                        res = _scan(work_repo, out, db, args)
                        print(f"scan: {res['files']} files "
                              f"@ {res['sha'][:12]}")
                        changes = updater._merge_changes(
                            updater._load_json_state(
                                db, "pending_changes", None),
                            updater.detect_changes(
                                db, work_repo, before,
                                updater._files_snapshot(db), out_dir=out),
                            updater._files_snapshot(db), scope.saved(db))
                        dbm.set_state(db, "pending_changes",
                                      json.dumps(changes))
                        planner._save_flow(db, "run_flow",
                                           {"stage": "plan"})
                    obj = planner.plan(work_repo, out, db, lang=lang)
                    print(f"plan: {len(obj.get('pages', []))} pages")
                    if existing:
                        # Re-plan carried unchanged pages over as 'done'.
                        # Those documenting a file that changed since the
                        # last scan (or an unconsumed update change set)
                        # must still be refreshed.
                        changes = updater._load_json_state(
                            db, "pending_changes", None) or \
                            {"changed": [], "added": [], "deleted": []}
                        touched = set(changes["changed"]) \
                            | set(changes["added"]) | set(changes["deleted"])
                        stale = updater.metadata_pages(db, touched)
                        for pid in stale:
                            db.execute(
                                "UPDATE pages SET status='pending', "
                                "attempts=0 WHERE id=?", (pid,))
                        if stale:
                            print(f"carry-over: {len(stale)} kept page(s) "
                                  "cover changed sources -> pending")
                    # The persisted change set is consumed either way —
                    # on a fresh wiki there is nothing to mark, but the
                    # set must not leak into the next run.
                    db.execute("DELETE FROM state WHERE key="
                               "'pending_changes'")
                    db.commit()
                    # Every change in this scan is now represented by page
                    # statuses, so the updater may trust the index.
                    dbm.set_state(db, "changes_captured_sha",
                                  dbm.get_state(db, "last_scanned_sha")
                                  or gen_sha)
                    planner._save_flow(db, "run_flow",
                                       {"stage": "generate"})
            if getattr(args, "reset", False) \
                    and not getattr(args, "dry_run", False):
                # Prompt-driven regeneration on the existing plan:
                # mark everything pending so no page is skipped as 'done'.
                # Skipped under --dry-run: a queue preview must not mutate
                # the page table.
                db.execute(
                    "UPDATE pages SET status='pending', attempts=0")
                db.commit()
            stats = generator.generate(
                work_repo, out, gen_db,
                max_pages=getattr(args, "max_pages") or None,
                dry_run=getattr(args, "dry_run", False), lang=lang)
            if gen_db is not db:
                gen_db.close()
            if stats.get("dry_run"):
                print("queue:", *stats["queue"], sep="\n  ")
            else:
                print(json.dumps(stats, indent=2))
                if db.execute("SELECT 1 FROM pages LIMIT 1").fetchone():
                    planner.render_index(db, out, repo_label, sha=gen_sha,
                                         lang=lang)
                if stats.get("aborted"):
                    print("ABORTED: circuit breaker — see .dwwm/logs/")
                    rc = 2
                # Advance the baseline only on a clean run — otherwise failed
                # or skipped pages would never be re-dirtied by the next diff.
                if not stats.get("aborted") and not stats.get("failed") \
                        and gen_sha:
                    dbm.set_state(db, "last_generated_sha", gen_sha)
                if args.cmd == "run":
                    planner._save_flow(db, "run_flow", None)
                    problems = verify.verify(out, db)
                    for pr in problems:
                        print("verify:", pr)
                    if problems:
                        rc = max(rc, 1)

        elif args.cmd == "update":
            stats = updater.update(
                work_repo, out, db, dep_depth=args.dep_depth,
                full=args.full, lang=lang, patch=not args.rewrite)
            print(json.dumps(stats, indent=2, ensure_ascii=False))
            planner.render_index(db, out, repo_label, sha=gen_sha,
                                 lang=lang)
            problems = verify.verify(out, db)
            for pr in problems:
                print("verify:", pr)
            if problems:
                rc = 1

        elif args.cmd == "verify":
            problems = verify.verify(out, db)
            if problems:
                for pr in problems:
                    print("FAIL:", pr)
                rc = 1
            else:
                print("verify: OK")
    except tasks.TasksPending as tp:
        # Packets are outstanding: report them and stop with exit code 3.
        # The pinned worktree stays in place — packet prompts point into
        # it — and the next invocation re-pins as usual.
        keep_worktree = True
        print(json.dumps({"status": "tasks-pending",
                          "tasks": tp.packets}, indent=2))
        rc = tasks.EXIT_PENDING
    except (planner.PlanError, scope.ScopeError) as e:
        print(f"error: {e}", file=sys.stderr)
        rc = 2
    finally:
        if pinned_sha and not keep_worktree:
            gitutil.remove_worktree(repo, worktree_path)
        # Teardown bookkeeping runs even when the command body raised
        # unexpectedly; the nested finally keeps a record_run failure
        # from skipping the close, and the close itself degrades to a
        # warning rather than masking the command's exit code.
        try:
            dbm.record_run(db, args.cmd,
                           time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                         time.gmtime(t0)),
                           time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                         time.gmtime()),
                           {"args": vars(args), "rc": rc})
        finally:
            _close_store(db)  # closing rewrites the wiki.db.b64 sidecar
    return rc


def _mermaid_check(paths: list[str]) -> int:
    """Standalone diagram check on already-generated markdown trees."""
    if not mermaid.available():
        print("error: mermaid validator not installed — "
              "run `make mermaid-setup` (requires node + npm)",
              file=sys.stderr)
        return 2
    files: list[Path] = []
    for t in [Path(p) for p in paths] or [Path("sample")]:
        if t.is_dir():
            files += [f for f in t.rglob("*.md") if ".dwwm" not in f.parts]
        elif t.is_file():
            files.append(t)
        else:
            print(f"error: path not found: {t}", file=sys.stderr)
            return 2
    errors = mermaid.check_files(files)
    for e in errors:
        print(f"{e['file']}:{e['line']}: {e['error']}")
    print(f"mermaid-check: {len(files)} files, {len(errors)} error(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
