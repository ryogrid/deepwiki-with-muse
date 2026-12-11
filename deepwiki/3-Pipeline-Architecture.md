# Pipeline Architecture
<details>
<summary>Relevant source files</summary>

- [`dwwm/cli.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/cli.py)
- [`dwwm/generator.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/generator.py)
- [`dwwm/indexer.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/indexer.py)
- [`dwwm/planner.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/planner.py)
- [`dwwm/tasks.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/tasks.py)
- [`dwwm/verify.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/verify.py)

</details>

The pipeline turns a git repository into a GitHub-renderable wiki in four stages — scan, plan, generate, verify — orchestrated by `dwwm/cli.py:main`. Its defining architectural choice is that the driver never invokes an agent itself: whenever a stage needs LLM work (designing the page tree, writing a page, triaging an update), it writes a *task packet* of files under `<OUT>/.dwwm/tasks/`, records it in the state DB, prints a JSON summary, and exits with code 3. An external orchestrator fulfils the packets with subagents and re-runs the identical command, which consumes the results and continues. Control therefore enters as repeated identical CLI invocations and leaves as exit codes plus packet files; data enters as a pinned source snapshot and leaves as Markdown pages, a `README.md` index, and the `wiki.db`/`wiki.db.b64` state store under `<OUT>/.dwwm/`.

Because one logical run spans many process invocations, all continuation state lives in the DB: flow rows (`run_flow`, `plan_flow`, `gen_flow`), the persisted change set, and the packet ledger. The source tree is pinned to a detached git worktree at `OUT/.dwwm/worktree` for the whole run — a resumed invocation re-pins the recorded `pinned_sha` rather than current `HEAD` — so every stage and every subagent documents the same commit even while the live repository keeps moving.

## Components

- [3.1 End-to-End Run Flow](3-Pipeline-Architecture/3.1-End-to-End-Run-Flow.md) — how `dwwm run` sequences scan → plan → generate → verify across exit-3 stops, including change-set capture, carryover re-dirtying, and baseline advancement.
- [3.2 Task Packet Protocol](3-Pipeline-Architecture/3.2-Task-Packet-Protocol.md) — the packet file layout, the five task kinds, the `pending → ready → consumed` ledger lifecycle, and result/done file formats.
- [3.3 Exit Code 3 and the Orchestrator Loop](3-Pipeline-Architecture/3.3-Exit-Code-3-and-the-Orchestrator-Loop.md) — the exit-code contract, the tasks-pending JSON, resume detection, and the orchestrator's side of the loop.

The stage implementations behind those pages: `dwwm/indexer.py:scan` builds the file index, `dwwm/planner.py:plan` produces the page tree (with a deterministic `fallback_plan` after two unusable planning answers), `dwwm/generator.py:generate` runs the consume/issue loop over pending pages, and `dwwm/verify.py:verify` mechanically checks the finished tree. Neighbouring subsystems: the state store in [5 State Store](5-State-Store.md), planning detail in [6 Planning the Page Tree](6-Planning-the-Page-Tree.md), generation detail in [7 Page Generation](7-Page-Generation.md), and verification in [11 Verification and Mermaid](11-Verification-and-Mermaid.md).

## Subsystem diagram

```mermaid
flowchart TD
    Orch["Orchestrator agent harness"] -->|"run / re-run identical command"| CLI["dwwm/cli.py main"]
    CLI -->|"pin detached worktree"| WT["OUT/.dwwm/worktree snapshot"]
    CLI -->|"stage 1"| IDX["dwwm/indexer.py scan"]
    CLI -->|"stage 2"| PLN["dwwm/planner.py plan"]
    CLI -->|"stage 3"| GEN["dwwm/generator.py generate"]
    CLI -->|"stage 4"| VER["dwwm/verify.py verify"]
    IDX --> DB[("wiki.db state store")]
    PLN --> DB
    GEN --> DB
    VER --> DB
    PLN -->|"issue packet"| TSK["dwwm/tasks.py issue / poll / consume"]
    GEN -->|"issue packets"| TSK
    TSK --> PKT["OUT/.dwwm/tasks packet files"]
    TSK --> DB
    PKT -->|"exit 3 JSON, fulfil, done markers"| Orch
    GEN --> PAGES["Markdown pages + README.md index"]
    VER --> PAGES
    WT --> IDX
    WT --> PLN
    WT --> GEN
```

## Data flow

1. **Setup and pinning** (`dwwm/cli.py:main`): resolve `--repo` (cloning a URL into `OUT/.dwwm/src-clone`), open the state DB, resolve the sticky wiki language, detect resume from flow rows/unconsumed packets, and pin `OUT/.dwwm/worktree` at `--at`, the recorded `pinned_sha`, or `HEAD`.
2. **Scan** (`dwwm/indexer.py:scan`): walk the pinned tree, upsert `files` rows (path, language, SHA-256, bytes, lines), prune vanished files, extract Go dependency edges. On a fresh `run`, the driver diffs the old and new indexes and persists `pending_changes` before planning, since a resumed invocation rescans nothing.
3. **Plan** (`dwwm/planner.py:plan`): issue a `plan-a<attempt>` packet containing a repo digest; on re-entry, parse and validate the returned structure JSON, write `.dwwm/structure.json`, apply it to the `pages`/`page_sources` tables, and carry unchanged pages over as `done`. Carried pages covering changed sources are flipped back to `pending` by the CLI.
4. **Generate** (`dwwm/generator.py:generate`): consume every completed page/translate/patch packet (validating each written page with `generator.validate_page`, restoring backups on failed updates), then issue one packet per page still needing work and raise `TasksPending`. Retries are capped at `MAX_ATTEMPTS = 2` per page per run; `CB_THRESHOLD = 3` consecutive terminal failures abort the run.
5. **Finish** (`dwwm/cli.py:main`, `dwwm/verify.py:verify`): render the `README.md` index, advance `last_generated_sha` only on a clean (non-aborted, zero-failure) run, clear `run_flow`, and verify structure — page files and statuses, relative links, source coverage, index coverage, mermaid presence and parse. Problems set exit 1; packet stops set exit 3; plan/clone/abort failures set exit 2.

## Shared data types

The stop signal every stage raises and only the CLI catches:

```python
# dwwm/tasks.py:TasksPending
class TasksPending(Exception):
    """The command must stop: packets are waiting for the orchestrator.
    Carries the packet summaries for the exit-3 JSON printout."""

    def __init__(self, packets: list[dict]):
        self.packets = packets
        super().__init__(f"{len(packets)} task packet(s) pending")
```

`packets` holds summary dicts (`id`, `kind`, `title`, `prompt_file`, `expected`, `attempt`) built by `dwwm/tasks.py:summary`; `EXIT_PENDING = 3` is the matching exit code. Task kinds split into text-returning and file-writing:

```python
# dwwm/tasks.py (kind constants)
KIND_PLAN = "plan"
KIND_TRIAGE = "triage"
KIND_PAGE = "page"
KIND_TRANSLATE = "translate"
KIND_PATCH = "patch"
RESULT_KINDS = (KIND_PLAN, KIND_TRIAGE)
FILE_KINDS = (KIND_PAGE, KIND_TRANSLATE, KIND_PATCH)
```

Cross-invocation continuation is JSON in the `state` table, via `planner._load_flow` / `planner._save_flow`: `run_flow` (`{"stage": "plan"|"generate"}`), `plan_flow` (attempt, errors, agent-ok flag), `gen_flow` (stats, terminal pages, consecutive failures), plus `pending_changes`, `pinned_sha`, and the `last_scanned_sha` / `last_generated_sha` baselines. The packet ledger itself is the `tasks` table (`id`, `kind`, `title`, `status`, `attempt`, `context`, `done_status`, `error`, `created_at`) with lifecycle `pending → ready → consumed`; see [3.2 Task Packet Protocol](3-Pipeline-Architecture/3.2-Task-Packet-Protocol.md) for the full schema.

## Key design decisions

- **Files are the transport, SQLite is the ledger.** Prompts, results and done markers are plain files any harness can fulfil; ordering, status and flow state live in the DB. Completion is detected by polling for `<id>.done.json` on the next invocation — no daemon, no watcher, no agent SDK in the driver.
- **Identical re-invocation is the resume API.** The orchestrator never passes resume flags; flow rows and unconsumed packets in the DB decide what an invocation does. Partial fulfilment is safe: completed packets are consumed, live ones are never re-issued, and the command simply exits 3 again.
- **One pinned snapshot per logical run.** The detached worktree and recorded `pinned_sha` keep scan, plan, generation and subagent reading consistent across stops; the worktree is deliberately kept in place on exit 3 because packet prompts point into it.
- **Failure is recorded, not hidden.** An error done-marker (or a corrupt one) counts as a failed attempt with feedback; two subagent errors in planning raise `PlanError` with no fallback, while two merely unusable answers fall back to a deterministic plan. The generation baseline advances only on a fully clean run so failures are re-dirtied by the next diff.
- **Teardown never masks the result.** Run recording and the `wiki.db.b64` sidecar save run in `finally` blocks and degrade to warnings, so the exit code — above all the exit-3 contract whose JSON is already printed — always stands.

Sources:
- `dwwm/cli.py`
- `dwwm/generator.py`
- `dwwm/indexer.py`
- `dwwm/planner.py`
- `dwwm/tasks.py`
- `dwwm/verify.py`

<sub>Generated by deepwiki-with-muse from `deepwiki-self` @ `79c847f06`</sub>
