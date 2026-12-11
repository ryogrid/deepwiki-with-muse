# Indexing and Git Integration

<details>
<summary>Relevant source files</summary>

- [`dwwm/gitutil.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/gitutil.py)
- [`dwwm/indexer.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/indexer.py)

</details>

This subsystem is the pipeline's front end: it turns "a repository, somewhere, at some commit" into the two things every later stage consumes — a consistent on-disk source tree to read, and an index of that tree in the [state store](5-State-Store.md). Two modules split the work. `dwwm/gitutil.py` is a thin, never-raising wrapper over the `git` CLI: it classifies `--repo` arguments, materialises managed clones, creates and removes the detached worktree that pins each run to one commit, and answers history questions (HEAD, ancestry, changed files) with sentinel values on failure. `dwwm/indexer.py` walks that pinned tree, hashes and classifies every file into the `files` table, prunes rows for vanished files, and builds the `deps` edge set — Go-only, since Go is the one language whose imports it parses.

Control enters from the CLI at the start of every `scan`, `plan`, `generate`, `update`, and `run` invocation: resolve the repository (cloning first if `--repo` is a URL), pin it, then scan it. Data leaves as database state — `files` and `deps` rows plus the `last_scanned_sha` and `excludes` state keys — and as the worktree path that task-packet prompts name for agents to read. Planning, generation, and incremental update never touch git or walk the tree themselves; they read the index and the pinned snapshot this subsystem prepared.

## Components

- [4.1 Repository Scanning and Exclusions](4-Indexing-and-Git-Integration/4.1-Repository-Scanning-and-Exclusions.md) — `indexer.scan`: tree walk, language classification, hashing with a size cap, exclusion rules (default dirs, `--exclude`, output dir, test files), and pruning of vanished files.
- [4.2 Go Dependency Extraction](4-Indexing-and-Git-Integration/4.2-Go-Dependency-Extraction.md) — regex-based Go import parsing, module-prefix filtering, per-package fan-out cap, the `deps` table, and reverse-dependency expansion for update.
- [4.3 Git Worktrees and Pinned Snapshots](4-Indexing-and-Git-Integration/4.3-Git-Worktrees-and-Pinned-Snapshots.md) — commit selection (`--at`, resumed `pinned_sha`, `HEAD`), detached worktree lifecycle at `<out>/.dwwm/worktree`, and the exit-3 rule that keeps the snapshot alive while packets are pending.
- [4.4 Clone URLs and Blob Links](4-Indexing-and-Git-Integration/4.4-Clone-URLs-and-Blob-Links.md) — URL-vs-path classification, managed clone creation/refresh, repository naming, and GitHub blob-link bases for source citations.

## Subsystem diagram

```mermaid
flowchart TD
    CLI["dwwm/cli.py main"] -->|"looks_like_url, ensure_clone"| CLONE["managed clone<br/>out/.dwwm/src-clone"]
    CLI -->|"resolve_rev, head_sha"| SHA["target commit"]
    SHA -->|"add_worktree / remove_worktree"| WT["pinned worktree<br/>out/.dwwm/worktree"]
    CLONE --> WT
    WT --> SCAN["indexer.scan"]
    SCAN -->|"upsert, prune"| FILES[("files table")]
    SCAN -->|"extract_go_deps"| DEPS[("deps table")]
    SCAN -->|"last_scanned_sha, excludes"| STATE[("state table")]
    FILES --> PLAN["planner"]
    FILES --> UPD["updater"]
    DEPS -->|"reverse_deps"| UPD
    WT -->|"paths named in packets"| AGENTS["agents via task packets"]
    GIT["gitutil queries<br/>changed_files, is_ancestor"] --> UPD
```

## Data flow

1. **Resolve the repository.** If `gitutil.looks_like_url` accepts the `--repo` argument, `gitutil.ensure_clone` clones it into the output directory's state area or refreshes the existing clone to the remote's current `HEAD`; otherwise the argument is a local path. Either way the result is one local checkout.
2. **Pin a commit.** The CLI picks `--at` if given, else the recorded `pinned_sha` when resuming a packet loop, else `gitutil.head_sha`. `gitutil.add_worktree` materialises that commit as a detached worktree; on failure the run warns and reads the live tree. See [4.3](4-Indexing-and-Git-Integration/4.3-Git-Worktrees-and-Pinned-Snapshots.md).
3. **Scan the snapshot.** `indexer.scan` walks the worktree, skipping excluded directories and test files, and upserts one `files` row per file with language, SHA-256 (or the `bigfile` sentinel above `HASH_LIMIT`), byte size, and line count. Rows for files that no longer exist are pruned, together with their `deps` edges. See [4.1](4-Indexing-and-Git-Integration/4.1-Repository-Scanning-and-Exclusions.md).
4. **Extract dependencies.** Still inside `scan`, `indexer.extract_go_deps` rebuilds `deps` from scratch: for each indexed Go file it parses imports, keeps in-module ones, and links the file to every file of the imported package (largest file only beyond `PKG_FANOUT_CAP`). See [4.2](4-Indexing-and-Git-Integration/4.2-Go-Dependency-Extraction.md).
5. **Record and commit.** `scan` stores `last_scanned_sha` (the worktree's `HEAD`, or `nogit`) and the sorted exclusion set, commits once, and returns `{files, pruned, sha}`. Later stages read only this committed index; the worktree itself is removed at command teardown unless packets are pending.

## Shared data types

There are no classes in either module; the subsystem's vocabulary is the `files`/`deps` row shapes it writes (defined by the state store, populated here), two result dictionaries, and a handful of module constants.

The scan result, returned by `dwwm/indexer.py:scan`:

```python
    return {"files": n_files, "pruned": len(stale), "sha": sha}
```

`files` counts files indexed in this scan, `pruned` counts stale rows deleted, and `sha` is the scanned tree's `HEAD` or the literal `nogit` when git cannot answer.

The change set, returned by `dwwm/gitutil.py:changed_files` (or `None` on any git failure, signalling callers to fall back to a full run):

```python
    out = {"modified": [], "added": [], "deleted": []}
```

Paths are repo-relative; renames are split into a `deleted` old path plus an `added` new path, and every status other than `A`/`D`/`R` counts as `modified`.

The constants that bound the indexer's behaviour, from `dwwm/indexer.py`:

```python
# Don't hash contents above this size — record metadata only (docs of these
# files are never page sources anyway).
HASH_LIMIT = 512 * 1024

# Cap per-package dep fan-out: packages larger than this link to their single
# largest file instead of every file, keeping `deps` small.
PKG_FANOUT_CAP = 40
```

Files above `HASH_LIMIT` are recorded with the digest sentinel `bigfile` and zero lines, so they still exist in the index (and can be pruned when they vanish) without paying to hash them. `PKG_FANOUT_CAP` bounds the `deps` table: importing a package with more than 40 indexed files links only to its largest file.

## Key design decisions

- **Git failures degrade, never abort.** Every `gitutil` function returns a sentinel (`None`, `False`, `[]`) on `OSError`, timeout, or non-zero exit, per the module docstring: non-git or history-rewritten repositories fall back to full runs. The two exceptions are an unresolvable explicit `--at` and a failed clone, where the user asked for something specific that cannot be honoured.
- **One snapshot per run, kept across packet stops.** Pinning isolates a run from a moving live repository, and the recorded `pinned_sha` extends that isolation across the exit-3 packet loop, so a multi-invocation run documents exactly one commit. The worktree is removed only when a command finishes without pending packets.
- **The index is rebuilt, not patched.** Each scan re-walks the tree, re-hashes files, and deletes and rebuilds `deps` wholesale. Simplicity wins over scan cost; the only incremental state is `page_sources`, which scanning deliberately preserves so a file that returns in a later commit re-dirties its page.
- **Go is the only language with dependency edges.** Import extraction is a regex heuristic, accepted noise and all, and only in-module imports count. Other languages contribute no edges, and incremental update falls back to direct file→page mapping for them.
- **Test files are invisible.** `_test.go` files are excluded from the index entirely — never documented, never counted as changes, never offered to agents — and stale `page_sources` rows pointing at them are cleaned up during scan.

Sources:
- `dwwm/gitutil.py`
- `dwwm/indexer.py`

<sub>Generated by deepwiki-with-muse from `deepwiki-self` @ `79c847f06`</sub>
