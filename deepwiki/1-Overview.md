# Overview
<details>
<summary>Relevant source files</summary>

- [`README.md`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/README.md)
- [`dwwm/cli.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/cli.py)
- [`dwwm/generator.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/generator.py)
- [`dwwm/planner.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/planner.py)
- [`dwwm/tasks.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/tasks.py)

</details>

deepwiki-with-muse is a self-hosted DeepWiki clone: pointed at a git
repository, it generates a numbered tree of Markdown wiki pages —
architecture overviews, per-module deep-dives, and Mermaid flow/sequence
diagrams — that render directly on GitHub's web interface. The driver is
a deterministic Python 3.10+ program (standard library only) in the
`dwwm` package; it contains no model calls. All documentation
intelligence is delegated to AI subagents through a **task-packet
protocol**: whenever the driver needs agent work (planning the page tree,
writing a page, triaging an update), it writes a packet under
`<OUT>/.dwwm/tasks/`, prints the pending packets as JSON, and stops with
exit code 3. An orchestrator (Muse, spawning one fresh-context
subagent per packet) fulfils the packets and re-runs the same command;
the driver validates the results and either finishes or stops again with
the next batch. Control therefore enters through `dwwm/cli.py:main` and
leaves as files: Markdown pages under the output directory, plus state in
`<OUT>/.dwwm/` (SQLite `wiki.db`, its Base64 sidecar `wiki.db.b64`,
`structure.json`, `tasks/`, `logs/`, `progress.json`).

Because state is persisted in SQLite, re-runs are incremental: `update`
diffs content hashes since the last run and regenerates only the pages
whose recorded sources changed. Every command that reads the target
repository does so through a detached `git worktree` pinned at one commit
(`OUT/.dwwm/worktree`), so a wiki always documents exactly one snapshot
even while the live repository keeps moving.

## Components

This overview has no child pages; the wiki's top-level sections are:

- [2 Getting Started and Entry Points](2-Getting-Started-and-Entry-Points.md) — CLI commands, Makefile/wrapper, and the Muse request templates.
- [3 Pipeline Architecture](3-Pipeline-Architecture.md) — how scan, plan, generate, update, and verify fit together.
- [4 Indexing and Git Integration](4-Indexing-and-Git-Integration.md) — repository walking, hashing, dependency edges, worktree pinning.
- [5 State Store](5-State-Store.md) — the SQLite schema and the `wiki.db.b64` sidecar.
- [6 Planning the Page Tree](6-Planning-the-Page-Tree.md) — repo digest, structure validation, deterministic fallback plan.
- [7 Page Generation](7-Page-Generation.md) — the packet loop, page validation, retries, and the circuit breaker.
- [8 Incremental Update](8-Incremental-Update.md) — change detection, triage, and in-place page patching.
- [9 Carryover Across Replans](9-Carryover-Across-Replans.md) — keeping unchanged pages when the tree is re-planned.
- [10 Prompt Templates](10-Prompt-Templates.md) — the per-language prompt sets rendered into packets.
- [11 Verification and Mermaid](11-Verification-and-Mermaid.md) — structural checks and the vendored Mermaid validator.
- [12 Glossary](12-Glossary.md) — terms used across the wiki.

## Subsystem diagram

```mermaid
flowchart TD
    User["User asks Muse in chat (PROMPT.md)"] --> Orch["Muse orchestrator"]
    Orch -->|"make wiki / scripts/run_wiki.sh"| CLI["dwwm/cli.py: main"]
    CLI --> Indexer["dwwm/indexer.py: scan"]
    CLI --> Planner["dwwm/planner.py: plan"]
    CLI --> Generator["dwwm/generator.py: generate"]
    CLI --> Updater["dwwm/updater.py: update"]
    CLI --> Verify["dwwm/verify.py: verify"]
    Planner --> Tasks["dwwm/tasks.py: issue / poll"]
    Generator --> Tasks
    Updater --> Tasks
    Tasks -->|"packets in OUT/.dwwm/tasks, exit 3"| Orch
    Orch -->|"one fresh subagent per packet"| Sub["Subagents write pages / result JSON"]
    Sub -->|"done.json markers"| Tasks
    Indexer --> DB[("OUT/.dwwm/wiki.db (SQLite)")]
    Planner --> DB
    Generator --> DB
    CLI -->|"pinned snapshot"| WT["OUT/.dwwm/worktree"]
    Generator --> Pages["OUT/*.md wiki pages + README index"]
```

## Data flow

A full generation (`dwwm run`, or `make wiki`) proceeds as follows:

1. `dwwm/cli.py:main` parses the subcommand, opens the state store in the
   output directory, and resolves `--repo`: a clone URL is materialized
   under `OUT/.dwwm/src-clone`, a local path is used as-is.
2. The source tree is pinned: a detached worktree at `--at` (default HEAD)
   is created at `OUT/.dwwm/worktree`, and every later read — including
   the paths named in packet prompts — goes through it. A run resuming
   after an exit-3 stop re-pins at the same commit it started from.
3. **scan** (`dwwm/indexer.py:scan`) walks the worktree respecting the
   built-in excludes plus `--exclude`, hashes files, and builds the
   dependency edge set in `wiki.db`. Go repositories get a real import
   graph; Go `*_test.go` files are never indexed. No packets are issued.
4. **plan** (`dwwm/planner.py:plan`) issues one packet whose prompt
   carries a bounded repo digest (at most `MAX_DIGEST_BYTES` = 24 KiB);
   the subagent answers with the page-tree JSON, which the driver
   validates (`dwwm/planner.py:validate_structure`, depth at most
   `MAX_DEPTH` = 3) and persists as `structure.json`. An unusable answer
   twice falls back to a deterministic per-directory plan
   (`dwwm/planner.py:fallback_plan`).
5. **generate** (`dwwm/generator.py:generate`) issues one packet per
   page, children first (`dwwm/generator.py:page_order`), capped
   breadth-first by `--max-pages` (default
   `dwwm/planner.py:MAX_PAGES_DEFAULT` = 120). Each returned page is
   validated by `dwwm/generator.py:validate_page`; failures get a new
   packet with the errors as feedback, up to
   `dwwm/generator.py:MAX_ATTEMPTS` = 2 attempts per page.
6. The driver renders the `README.md` index
   (`dwwm/planner.py:render_index`), stamps every page footer with the
   pinned commit SHA, and runs **verify** (`dwwm/verify.py:verify`):
   planned pages exist, links resolve, fences balance, diagrams parse.
7. Later, **update** (`dwwm/updater.py:update`) never re-plans: it diffs
   the index since the last run and refreshes only affected pages,
   patching them in place by default.

At any packet-issuing step the flow above can stop: the command prints
`{"status": "tasks-pending", "tasks": [...]}` and exits 3, keeping the
pinned worktree in place for the subagents. Re-running the identical
command consumes the results and continues.

## Shared data types

The vocabulary shared by every subsystem is the task packet. Its kinds
and the exception that carries a pending batch are defined in
`dwwm/tasks.py:EXIT_PENDING` and `dwwm/tasks.py:TasksPending`:

```python
EXIT_PENDING = 3

# Task kinds. plan/triage return their answer as text (result file);
# page/translate/patch write or edit a target file.
KIND_PLAN = "plan"
KIND_TRIAGE = "triage"
KIND_PAGE = "page"
KIND_TRANSLATE = "translate"
KIND_PATCH = "patch"
RESULT_KINDS = (KIND_PLAN, KIND_TRIAGE)
FILE_KINDS = (KIND_PAGE, KIND_TRANSLATE, KIND_PATCH)


class TasksPending(Exception):
    """The command must stop: packets are waiting for the orchestrator.
    Carries the packet summaries for the exit-3 JSON printout."""

    def __init__(self, packets: list[dict]):
        self.packets = packets
        super().__init__(f"{len(packets)} task packet(s) pending")
```

- `EXIT_PENDING` is the exit code that means "packets are waiting; fulfil
  them and re-run". Exit 0 means finished, 1 means verify/update found
  problems, 2 means a usage or planning error.
- The five kinds split into `RESULT_KINDS` (plan, triage — the subagent
  answers with JSON in `<id>.result.json`) and `FILE_KINDS` (page,
  translate, patch — the subagent writes or edits the target file named
  in the packet metadata). Every kind is completed by writing
  `<id>.done.json` last, `{"status": "ok"}` or
  `{"status": "error", "message": ...}`; an error counts as a failed
  attempt with the message as feedback.
- `TasksPending.packets` holds the orchestrator-facing summaries of the
  outstanding batch; `dwwm/cli.py:main` catches the exception, prints
  them as JSON, and returns `EXIT_PENDING`.

Packet metadata itself is a JSON object written by
`dwwm/tasks.py:issue`: `id`, `kind`, `title`, `prompt_file`, `expected`
(the artefacts the subagent must produce), `attempt`, and `issued_at`.
Packet rows also live in the `tasks` table of `wiki.db` with statuses
pending → ready → consumed; attempts are counted when a packet is issued.

## Key design decisions

- **The driver never runs an agent.** Packets are the only seam between
  the deterministic driver and the model; subagents are always
  fresh-context, with no sessions to resume and no per-task timeouts.
- **One pinned snapshot.** All reads go through a detached worktree at a
  single commit, kept in place while packets are pending and re-pinned
  at the same SHA on resume, so a multi-invocation run documents one
  commit even if the repository moves meanwhile.
- **State travels with the wiki.** The SQLite state is delivered inside
  the output tree as `.dwwm/wiki.db.b64`; opening a wiki restores
  `wiki.db` from the sidecar when only the sidecar is present, and every
  finished run re-encodes it, so the pushed wiki is ready for the next
  incremental `update`.
- **Sticky output language.** `--lang en|ja` selects the wiki language;
  omitting it keeps the language recorded in `wiki.db` rather than
  silently translating back to English. File names are always English
  ASCII; switching language translates untouched pages in place.
- **Test code is out of scope.** Go `*_test.go` files are never indexed,
  so they never become page sources or count as changes on `update`.
- **Degrading checks.** The vendored Mermaid validator
  (`tools/mermaid-validator/`, Node + Puppeteer) is optional: when
  installed, invalid diagrams are retried during generation and fail
  `verify`; when absent, diagram checks degrade to "a mermaid fence
  exists".

Sources:
- `README.md`
- `dwwm/cli.py`
- `dwwm/generator.py`
- `dwwm/planner.py`
- `dwwm/tasks.py`

<sub>Generated by deepwiki-with-muse from `deepwiki-self` @ `79c847f06`</sub>
