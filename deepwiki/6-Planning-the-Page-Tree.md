# Planning the Page Tree
<details>
<summary>Relevant source files</summary>

- [`dwwm/planner.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/planner.py)
- [`prompts/en/plan_structure.md`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/prompts/en/plan_structure.md)

</details>

Planning is the pipeline stage that decides the wiki's shape: which pages exist, their dotted ids, titles, file paths, hierarchy, and which source files each page covers. It lives almost entirely in `dwwm/planner.py`, driven by the prompt template `prompts/<lang>/plan_structure.md`. Data enters as the file index in the state store (see [4 Indexing and Git Integration](4-Indexing-and-Git-Integration.md) and [5 State Store](5-State-Store.md)) plus the repository itself for manifest/README excerpts; control enters from the CLI's plan/run commands. Data leaves as rows in the `pages`/`page_sources` tables, a persisted `.dwwm/structure.json`, and the generated `README.md` topic index — the exact inputs [7 Page Generation](7-Page-Generation.md) then works from. The agent is never invoked directly: planning issues a task packet and stops, and a later invocation consumes the answer.

## Components

- [6.1 Repository Digest](6-Planning-the-Page-Tree/6.1-Repository-Digest.md) — `repo_digest` builds the bounded (≤24 KiB) textual summary of the repo that seeds the planning prompt.
- [6.2 Structure Validation and ASCII Filenames](6-Planning-the-Page-Tree/6.2-Structure-Validation-and-ASCII-Filenames.md) — `validate_structure` checks the agent's JSON tree; `ascii_files` repairs non-ASCII file paths instead of rejecting the plan.
- [6.3 Applying Structure and the Fallback Plan](6-Planning-the-Page-Tree/6.3-Applying-Structure-and-the-Fallback-Plan.md) — `apply_structure` replaces the page tree in the DB; `fallback_plan` builds a deterministic directory-based tree when agent answers are unusable.
- [6.4 Plan Flow, Retries and Carryover Hook](6-Planning-the-Page-Tree/6.4-Plan-Flow-Retries-and-Carryover-Hook.md) — `plan()` as a resumable two-attempt state machine over task packets, with the carryover snapshot/hook around it.
- [6.5 Topic Index Rendering](6-Planning-the-Page-Tree/6.5-Topic-Index-Rendering.md) — `render_index` writes the deterministic `README.md` topic index from the `pages` table.

## Subsystem diagram

```mermaid
flowchart TD
    IDX["files index in wiki.db<br/>(dwwm/db.py)"] --> DIG["repo_digest()<br/>dwwm/planner.py"]
    REPO["target repository<br/>manifests, README"] --> DIG
    OLD["existing pages table"] --> SNAP["carryover.snapshot()<br/>dwwm/carryover.py"]
    SNAP --> DESC["carryover.describe()"]
    DIG --> PLAN["plan()<br/>dwwm/planner.py"]
    DESC --> PLAN
    TPL["prompts/lang/plan_structure.md<br/>+ conventions.md"] --> PLAN
    PLAN -->|"issue plan-a1 / plan-a2 packet"| TASKS["task packets<br/>dwwm/tasks.py"]
    TASKS -->|"consume result"| PLAN
    PLAN --> VAL["ascii_files() +<br/>validate_structure()"]
    VAL -->|valid| APPLY["apply_structure()"]
    VAL -->|"unusable twice"| FB["fallback_plan()"]
    FB --> APPLY
    APPLY --> PAGES["pages + page_sources<br/>tables"]
    APPLY --> CARRY["carryover.carry_over()"]
    PAGES --> RENDER["render_index()"]
    RENDER --> README["OUT/README.md<br/>topic index"]
    PAGES --> GEN["7 Page Generation"]
```

## Data flow

1. The CLI calls `dwwm/planner.py:plan` with the repo path, output directory, DB connection and wiki language. `plan` first snapshots the current tree via `carryover.snapshot(db)` so a re-plan can preserve generated pages.
2. If a completed `plan-a<N>` packet is ready, `plan` consumes it (`tasks.consume`), reads the answer text, parses it leniently (strict JSON, then outermost-brace extraction), repairs file names with `ascii_files`, and checks it with `validate_structure`.
3. A valid structure is persisted to `.dwwm/structure.json`, applied to the DB by `apply_structure` (parents first, all pages `pending`, test files filtered out of `page_sources`), and passed through the carryover hook `_carry`, which returns the structure dict with a `carryover` summary attached.
4. An unusable first answer triggers a retry: `plan` renders `plan_structure.md` again with the validation errors appended, issues packet `plan-a2`, saves the flow state, and raises `tasks.TasksPending` so the driver stops (exit 3) for the orchestrator.
5. An unusable second answer is terminal: if the agent completed at least one packet, `fallback_plan`'s deterministic tree is applied through the same path; if the agent errored on every attempt, `PlanError` aborts the run with no plan written.
6. With nothing issued yet, `plan` builds the prompt context — `repo_digest(repo, db)`, the git blob base, and `carryover.describe(snap)` for the existing tree — renders the template with `render_template`, issues `plan-a1`, and raises `TasksPending`. A live (issued, unfinished) packet just re-raises `TasksPending` unchanged.
7. Separately, after generation or update, the CLI calls `render_index` to rewrite `README.md` from whatever tree the DB currently holds.

## Shared data types

The structure object exchanged between the agent, the validator, the applier and the fallback is a plain dict defined by the prompt's output contract (`prompts/en/plan_structure.md`):

```json
{
  "pages": [
    {
      "id": "2.3.1",
      "title": "Join Optimization",
      "file": "2-Core-Architecture/2.3-Planner/2.3.1-Join-Optimization.md",
      "parent": "2.3",
      "kind": "leaf",
      "sources": ["internal/planner/join.go"],
      "diagrams": ["sequence", "flowchart"]
    }
  ]
}
```

- `id` — dotted outline number, depth ≤ `MAX_DEPTH = 3`; a child's id must extend its `parent`'s id.
- `file` — ASCII kebab-case path mirroring the id hierarchy; never `README.md` (reserved for the topic index).
- `kind` — `index` (exactly one, the project overview), `section` (overview with children), or `leaf`.
- `sources` — repo-relative files the page covers; the prompt asks for 10–30 per leaf and coverage of every non-trivial source file.
- `diagrams` — declared Mermaid types for the page; carried in `structure.json` but not stored in the DB.

The resumable flow state persisted in the `state` table under `plan_flow` (`dwwm/planner.py:plan`):

```python
    flow = _load_flow(db, "plan_flow") or \
        {"attempt": 0, "errs": [], "agent_ok": False}
```

`attempt` numbers the packets (`plan-a1`, `plan-a2`), `errs` feeds the retry prompt, and `agent_ok` (the agent completed at least one packet) decides fallback versus `PlanError` abort. The row is deleted on every terminal path.

Module constants bounding the stage (`dwwm/planner.py`): `MAX_DIGEST_BYTES = 24 * 1024`, `MAX_DEPTH = 3`, `MAX_PAGES_DEFAULT = 120` (matching the prompt's "aim for 40–120 pages"), and `LANG_NAMES = {"en": "English", "ja": "日本語"}` for template rendering.

## Key design decisions

- **The agent plans, the driver validates.** The tree's semantics (grouping by subsystem, depth, coverage) come from the agent exploring the repo; everything checkable — id shape, parent consistency, path safety, ASCII file names, exactly one index page — is enforced deterministically by `validate_structure`, and violations become retry feedback rather than silent repairs (except non-ASCII file names, which `ascii_files` rewrites deterministically so one bad path cannot sink a plan).
- **Two attempts, then a floor.** One retry with the concrete error list appended; after that, a deterministic directory-based fallback guarantees the pipeline can proceed — but only if the agent actually completed a packet. If it never did, `PlanError` aborts instead of persisting a meaningless plan that later runs would resume.
- **Re-plans are conservative by prompt and by mechanism.** The template instructs the agent to keep existing ids/titles/files, append new pages after existing siblings, and never renumber; the carryover hook then matches surviving pages and moves their files, so even a renumbering plan does not force full regeneration (see [9 Carryover Across Replans](9-Carryover-Across-Replans.md)).
- **Planning is resumable, not blocking.** `plan()` does one unit of work per invocation — consume one packet or issue one — with all continuation state in packet files plus the `plan_flow` row. This is the same packet seam every agent-backed stage uses (see [3 Pipeline Architecture](3-Pipeline-Architecture.md)).
- **The index is chrome, not a page.** `README.md` is rendered deterministically from the DB after generation/update, never agent-written, and the validator reserves the name.

Sources:
- `dwwm/planner.py`
- `prompts/en/plan_structure.md`

<sub>Generated by deepwiki-with-muse from `deepwiki-self` @ `79c847f06`</sub>
