# Incremental Update

<details>
<summary>Relevant source files</summary>

- [`dwwm/updater.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/updater.py)
- [`dwwm/generator.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/generator.py)

</details>

Incremental update is the path that keeps an existing wiki current without re-planning or regenerating everything: `dwwm/updater.py:update` detects which repository files changed since the wiki was last generated, selects exactly the pages those changes touch, and hands that page set — with a per-page reason and changed-file list — to the same generation loop used for a fresh build (`dwwm/generator.py:generate`). Control enters from the `update` command (see [2 Getting Started and Entry Points](2-Getting-Started-and-Entry-Points.md)); data enters from the state store's `files` and `page_sources` tables and the git history (see [5 State Store](5-State-Store.md) and [4 Indexing and Git Integration](4-Indexing-and-Git-Integration.md)); it leaves as regenerated page files, an updated page tree in the database, and a summary dict. Like the rest of the pipeline it is packet-driven: when triage or page packets are outstanding it raises `tasks.TasksPending` and the caller re-invokes it once subagents have fulfilled them (see [3 Pipeline Architecture](3-Pipeline-Architecture.md)).

A change never triggers a re-plan. Only `--full` does that: it rescans, re-plans, marks every page `pending`, and regenerates all of them — with page carryover across the new plan handled by [9 Carryover Across Replans](9-Carryover-Across-Replans.md).

## Components

- [8.1 Change Detection](8-Incremental-Update/8.1-Change-Detection.md) — diffing the `files` table across a rescan, supplemented by the git diff since `last_generated_sha`, to produce the changed/added/deleted file sets.
- [8.2 Dirty Page Computation](8-Incremental-Update/8.2-Dirty-Page-Computation.md) — mapping changed files to pages through recorded `page_sources`, plus reverse-dependency candidates and uncovered code files.
- [8.3 Update Triage](8-Incremental-Update/8.3-Update-Triage.md) — the agent call that judges which further pages a change affects, assigns uncovered files, and proposes new or removed pages, with strict JSON validation.
- [8.4 Adding and Removing Pages](8-Incremental-Update/8.4-Adding-and-Removing-Pages.md) — appending new pages with the next free id (nothing is renumbered), removing subtrees, and fixing up links and structure metadata.
- [8.5 Patch Versus Rewrite Updates](8-Incremental-Update/8.5-Patch-Versus-Rewrite-Updates.md) — refreshing each selected page by targeted in-place edits guided by the code diff, or by a full rewrite when patching is not applicable or fails.

## Subsystem diagram

```mermaid
flowchart TD
    CLI["update command"] --> UPD["dwwm/updater.py:update"]
    UPD -->|full| PLAN["dwwm/planner.py:plan<br/>re-plan, all pages pending"]
    UPD --> SCAN["dwwm/indexer.py:scan<br/>refresh files table"]
    SCAN --> DET["updater.py:detect_changes<br/>changed / added / deleted"]
    DET --> DIRTY["updater.py:compute_dirty<br/>metadata pages, candidates, uncovered"]
    DIRTY --> TRI["updater.py:triage<br/>agent packet, validated JSON"]
    TRI --> MAT["materialize<br/>add_page / remove_page<br/>pages to pending, feedback persisted"]
    MAT --> GEN["dwwm/generator.py:generate<br/>patch or rewrite packets"]
    PLAN --> GEN
    GEN --> OUT["page files in OUT<br/>re-stamped at HEAD"]
    GEN --> DB[("state store<br/>pages, page_sources, state")]
    UPD --> DB
```

## Data flow

1. **Resume check.** `dwwm/updater.py:update` first loads the persisted `update_flow` state. If a previous invocation of the same update stopped at the generation packets, detection, triage, and materialization are already persisted and it goes straight to generation; a persisted `full` flow likewise resumes the full regeneration.
2. **Change detection.** Otherwise it snapshots the `files` table, rescans with the excludes recorded at scan time, snapshots again, and calls `dwwm/updater.py:detect_changes`. The result is merged with any persisted `pending_changes` from an earlier aborted run (`dwwm/updater.py:_merge_changes`) and persisted before any agent call, so an aborted triage loses nothing. See [8.1 Change Detection](8-Incremental-Update/8.1-Change-Detection.md).
3. **No-op exit.** If nothing changed, no page is left non-`done` by an earlier run, and no page needs translation into the target language, the baseline `last_generated_sha` advances to HEAD and the update returns `{"mode": "noop"}`.
4. **Dirty computation.** `dwwm/updater.py:compute_dirty` splits the change into metadata pages (their recorded sources changed — no parent propagation), reverse-dependency candidates that are only hints, and uncovered code files no page documents. See [8.2 Dirty Page Computation](8-Incremental-Update/8.2-Dirty-Page-Computation.md).
5. **Triage.** `dwwm/updater.py:triage` asks an agent which additional pages are related, which existing page should adopt each uncovered file, which new pages to create, and which pages to remove; `dwwm/updater.py:validate_triage` strictly validates the JSON. If triage fails, uncovered files stay queued in `pending_changes` so the next update re-triages them. See [8.3 Update Triage](8-Incremental-Update/8.3-Update-Triage.md).
6. **Materialization.** New pages are appended (`dwwm/updater.py:add_page`), removed subtrees deleted (`dwwm/updater.py:remove_page`), parents of new pages and pages linking to removed pages are added to the refresh set with explanatory reasons, and every selected page is marked `pending` with its feedback (`files` + `reason`) persisted as `pending_feedback`. See [8.4 Adding and Removing Pages](8-Incremental-Update/8.4-Adding-and-Removing-Pages.md).
7. **Generation.** Every non-`done` page — selected pages plus leftovers of interrupted runs — is regenerated via `dwwm/generator.py:generate` restricted to that set, each existing page refreshed by patch or rewrite according to its feedback. Pages in another language that the change did not select are translated instead. See [8.5 Patch Versus Rewrite Updates](8-Incremental-Update/8.5-Patch-Versus-Rewrite-Updates.md) and [7 Page Generation](7-Page-Generation.md).
8. **Baseline advance.** Only a clean run (not aborted, no failed pages) advances `last_generated_sha` to HEAD and clears `pending_feedback`; otherwise the feedback of unfinished pages is retained so the next update retries them with their reasons intact.

## Shared data types

The subsystem passes plain dicts, not classes. The change set produced by `dwwm/updater.py:detect_changes` and persisted as `pending_changes`:

```python
{"changed": [...], "added": [...], "deleted": [...]}  # sorted path lists
```

The dirty computation result from `dwwm/updater.py:compute_dirty`:

```python
{"pages": {pid: [files]},        # metadata pages to refresh
 "candidates": {pid: [files]},   # reverse-dep hints for triage only
 "uncovered": [...]}             # changed/added code files no page covers
```

The per-page feedback handed to the generator (persisted as `pending_feedback`, keyed by page id) is `{"files": [...], "reason": str}` with an optional `"rewrite": True` flag that forces a full rewrite instead of a patch — set for leftover pages with no recorded change and for pages that failed in an earlier run. The `reasons` dict in the summary groups selected page ids by cause: `metadata`, `agent`, `new`, `parent-of-new`, `removed`, `linker`, and `leftover-pending`.

Two module constants shape selection: `dwwm/updater.py:NON_CODE_LANGS` (`markdown`, `json`, `yaml`, `toml`, `other`) — files in these languages can dirty pages that list them as sources but never create new pages on their own — and the triage prompt bounds `MAX_LIST_FILES = 300`, `MAX_CATALOG_PAGES = 400`, `MAX_CATALOG_SOURCES = 8`.

## Key design decisions

- **The page set is exact, not heuristic.** One update regenerates (a) pages whose recorded sources changed, (b) pages triage judges related, (c) new pages triage creates — plus link bookkeeping (parents of new pages, linkers to removed pages) and leftovers. Reverse-dependency candidates never auto-dirty a page; they are hints for the triage agent.
- **No re-planning on change.** Page ids are stable: new pages take the next free id under their parent and nothing is renumbered, so existing links and history stay valid. Re-planning is reserved for `--full`.
- **State is persisted before every agent call.** `pending_changes`, `pending_feedback`, and the `update_flow` record mean an interruption at any packet boundary resumes without re-detecting, re-triaging, or losing refresh reasons.
- **The baseline only advances on a clean run.** `last_generated_sha` moves to HEAD only when nothing aborted or failed, so a partially applied update is retried against the same baseline rather than silently forgotten.
- **Refresh is cheaper than regeneration by default.** Selected pages are patched in place from the code diff when their structure allows it, escalating to a rewrite only when triage demands it, the page is unsound, or the patch fails validation (see [8.5 Patch Versus Rewrite Updates](8-Incremental-Update/8.5-Patch-Versus-Rewrite-Updates.md)).
- **Test files are invisible.** The scan excludes them, and change detection, feedback persistence, and source recording all filter them out again, so an index built before that rule does not report every test file as deleted.

Sources:

- `dwwm/updater.py`
- `dwwm/generator.py`

<sub>Generated by deepwiki-with-muse from `deepwiki-self` @ `79c847f06`</sub>
