# Carryover Across Replans

<details>
<summary>Relevant source files</summary>

- [`dwwm/carryover.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/carryover.py)
- [`dwwm/planner.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/planner.py)

</details>

Carryover is what makes re-planning cheap. A re-plan (see [6 Planning the Page Tree](6-Planning-the-Page-Tree.md)) replaces the whole page tree, and page identity is the dotted number baked into both the id and the file name — so inserting one section renumbers every later page, and without carryover the whole wiki would be regenerated. Instead, `dwwm/carryover.py` matches each new page to its old counterpart, moves the existing file to its new path, keeps it `done` with its recorded sources and language, rewrites inter-page links for the moves, and deletes the files of pages that no longer exist. Only genuinely new, changed-kind, or broken-link pages are left for generation (see [7 Page Generation](7-Page-Generation.md)).

Control enters from `dwwm/planner.py:plan`, which snapshots the old tree before planning, shows it to the planning agent, and applies carryover after the new structure lands in the database. Everything in this subsystem is deterministic — no agent call, no fuzzy matching — and conservative: an ambiguous match is treated as no match, costing one regeneration rather than risking a page that silently documents the wrong topic.

## Components

- [9.1 Matching Old Pages to a New Plan](9-Carryover-Across-Replans/9.1-Matching-Old-Pages-to-a-New-Plan.md) — snapshotting and describing the old tree, and the two-pass one-to-one match: number-stripped path first, then title under an already-matched parent.
- [9.2 Link Rewriting and File Moves](9-Carryover-Across-Replans/9.2-Link-Rewriting-and-File-Moves.md) — applying the match: two-phase file moves, deletions, `done`/source/language restoration, relative-link rewriting, and demotion of pages linking to removed pages.

## Subsystem diagram

```mermaid
flowchart TD
    PLAN["dwwm/planner.py:plan"] --> SNAP["carryover.py:snapshot<br/>old pages + sources"]
    SNAP --> DESC["carryover.py:describe<br/>bounded existing-tree listing"]
    DESC --> AGENT["planning packet<br/>new structure JSON"]
    AGENT --> APPLY["planner.py:apply_structure<br/>new tree replaces old in db"]
    APPLY --> CARRY["planner.py:_carry"]
    SNAP --> CARRY
    CARRY --> MATCH["carryover.py:match_pages<br/>new id to old id"]
    MATCH --> MOVE["carryover.py:carry_over<br/>move files, keep done,<br/>delete vanished, rewrite links"]
    MOVE --> DB[("state store<br/>pages, page_sources")]
    MOVE --> OUT["page files in OUT"]
    MOVE --> SUM["summary in obj carryover<br/>format_summary printed"]
    SUM --> GEN["generator: only new / regen /<br/>stale-link pages pending"]
```

## Data flow

1. **Snapshot.** `dwwm/planner.py:plan` calls `dwwm/carryover.py:snapshot` before anything else, capturing the old page rows and each page's recorded `page_sources` — both are about to be replaced in the database. On a fresh wiki the snapshot is empty and carryover is a no-op.
2. **Describe.** The planning prompt receives `dwwm/carryover.py:describe` output as `existing_structure`: a bounded listing (at most 300 pages, 3 sources each, 20 KiB) of the current tree, so the planner can reuse titles and slugs — which is exactly what the matcher keys on.
3. **Plan and apply.** The planning packet returns a structure; the planner validates it, writes `structure.json`, and `apply_structure` replaces the page tree in the database. The deterministic fallback plan goes through the same path.
4. **Carry.** `dwwm/planner.py:_carry` calls `dwwm/carryover.py:carry_over` with the snapshot, prints the formatted summary when there was an old tree, and attaches the summary dict to the returned structure object as `obj["carryover"]`.
5. **Match.** Inside `carry_over`, `dwwm/carryover.py:match_pages` pairs new ids to old ids one-to-one: unique number-stripped file paths first, then unique titles under already-matched parents, parents before children. See [9.1 Matching Old Pages to a New Plan](9-Carryover-Across-Replans/9.1-Matching-Old-Pages-to-a-New-Plan.md).
6. **Apply.** Matched files move (two-phase, via `.dwwm/carry-tmp`), kept pages regain `done` status plus their old language and sources, vanished pages' files are deleted, empty directories pruned, and relative links in every surviving page are rewritten for the new layout. Pages linking to removed pages are demoted to `pending`. See [9.2 Link Rewriting and File Moves](9-Carryover-Across-Replans/9.2-Link-Rewriting-and-File-Moves.md).
7. **Generate the remainder.** Whatever carryover left `pending` — new pages, kind-changed pages, stale-link pages — is what the generation loop then writes, so a re-plan that mostly renumbers costs almost no agent work.

## Shared data types

The snapshot passed from planner to carryover:

```python
def snapshot(db: sqlite3.Connection) -> dict:
    """Old page tree + recorded sources, taken before apply_structure."""
    pages = dbm.all_pages(db)
    return {"pages": pages,
            "sources": {p["id"]: dbm.page_sources(db, p["id"])
                        for p in pages}}
```

The match itself is a plain `dict[str, str]` of `new id -> old id`, one-to-one, containing only matched pairs. The result summary returned by `carry_over` and stored in `obj["carryover"]`:

```python
summary = {"carried": [], "moved": [], "removed": [], "new": [],
           "regen": [], "relinked": [], "stale_links": []}
```

`carried`/`moved` are pages kept `done` (in place, or with an `"old -> new"` path string); `removed` lists deleted old files; `new` and `regen` are the pages generation still owes; `relinked` lists pages whose link text changed; `stale_links` lists pages demoted for linking to a removed page.

## Key design decisions

- **Identity survives renumbering, not renaming.** The primary match key is the file path with dotted-number prefixes stripped from every component, so pure renumbering always matches; a renamed slug falls back to title matching, and only under a parent that already matched.
- **Ambiguity means regeneration.** Duplicate keys or titles match nothing. A missed match costs one page regeneration; a wrong match would publish a `done` page about the wrong topic.
- **Kept means really kept.** A page stays `done` only if it was `done`, kept the same `kind`, and its file exists; its recorded sources and language are restored from the snapshot because they describe the existing text — the baseline incremental update diffs against (see [8 Incremental Update](8-Incremental-Update.md)).
- **Moves cannot clobber.** All move sources are staged into `.dwwm/carry-tmp` before any destination is written, so chained and swapped paths — the normal product of renumbering — are safe.
- **Broken links demote instead of dangling.** Link rewriting fixes what it can mechanically; a link to a removed page sends its page back to `pending` for an agent to fix with knowledge of the new tree.
- **The planner is shown the old tree.** Carryover starts before planning: describing the existing structure in the prompt makes the planner reuse slugs and titles, which is what makes most pages match in the first pass.
- **Paths are guarded.** Nothing outside the output directory, `README.md`, or `.dwwm/` is ever moved or deleted, whatever the plan or snapshot contains.

Sources:

- `dwwm/carryover.py`
- `dwwm/planner.py`

<sub>Generated by deepwiki-with-muse from `deepwiki-self` @ `79c847f06`</sub>
