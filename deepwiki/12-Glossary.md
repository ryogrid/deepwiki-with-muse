# Glossary
<details>
<summary>Relevant source files</summary>

- [`README.md`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/README.md)
- [`dwwm/db.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/db.py)
- [`dwwm/tasks.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/tasks.py)

</details>

This page defines the vocabulary used across the wiki, as the code and `README.md` use it. The single most important distinction is between the **driver** — the deterministic Python program (`python -m dwwm`, the `dwwm/` package) that scans, plans, validates, and keeps state — and the **agent**, which does all documentation intelligence but is never invoked by the driver. They communicate only through **task packets** on disk, coordinated by an **orchestrator** (Muse in chat, spawning one fresh-context subagent per packet). Everything else — page tree, pinned snapshot, sidecar, triage, patch — hangs off that split.

## Responsibilities

- Give one canonical definition for each term that appears in multiple sections, so child pages do not redefine them inconsistently.
- Tie each term to where it lives in code or on disk (`dwwm/tasks.py`, `dwwm/db.py:SCHEMA`, `<OUT>/.dwwm/...`) so a reader can go from word to implementation.
- Record the exact status/kind vocabularies stored in SQLite, since several checks and flows branch on those literal strings.

## Processing flow

The terms below are easiest to place on the pipeline they belong to: scan indexes the pinned snapshot into the state DB, plan turns a digest into the page tree via a packet, generate issues one packet per page, update re-issues packets only for affected pages, and verify audits the result — with the driver stopping at exit code 3 whenever packets are outstanding.

```mermaid
flowchart TD
    REPO["target repository"] --> PIN["pinned snapshot: detached worktree at OUT/.dwwm/worktree"]
    PIN --> SCAN["scan: files + deps tables in wiki.db"]
    SCAN --> PLAN["plan: structure.json page tree"]
    PLAN --> GEN["generate: one page packet per page"]
    GEN --> PKT["task packets in OUT/.dwwm/tasks/"]
    PKT -->|"driver stops, exit code 3"| ORCH["orchestrator spawns subagent per packet"]
    ORCH -->|"done.json written, re-run command"| GEN
    GEN --> WIKI["wiki pages + README.md index"]
    WIKI --> UPD["update: diff, triage, patch or rewrite affected pages"]
    UPD --> PKT
    WIKI --> VER["verify: structure, links, coverage, mermaid parse"]
    DB["wiki.db + wiki.db.b64 sidecar"] --- SCAN
    DB --- PLAN
    DB --- GEN
```

## Key files

| File | Role |
| --- | --- |
| `README.md` | User-facing definitions: pipeline stages, task-packet loop, snapshot pinning, output layout, language rules. |
| `dwwm/tasks.py:issue` / `poll` / `consume` | Packet lifecycle: write packet files and a `pending` row, detect `done.json`, mark `consumed`. |
| `dwwm/tasks.py:TasksPending` / `EXIT_PENDING` | The stop-and-wait signal: exception carrying packet summaries, exit code 3. |
| `dwwm/db.py:SCHEMA` | The state vocabulary: `files`, `deps`, `pages`, `page_sources`, `state`, `runs`, `tasks` tables. |
| `dwwm/db.py:open_db` / `save_sidecar` | State DB location (`<OUT>/.dwwm/wiki.db`) and its Base64 sidecar delivery form. |

## Terms

| Term | Meaning |
| --- | --- |
| **Driver** | The deterministic Python program (`dwwm/` package, run as `python -m dwwm` or via Make targets). It scans, plans, validates, and persists state; it never calls an agent itself (`dwwm/tasks.py` module docstring). |
| **Agent / subagent** | The AI worker that fulfils one task packet with fresh context — no session resume between packets, by design. All documentation intelligence is delegated to agents. |
| **Orchestrator** | Whoever drives the loop between driver and agents: Muse in chat, spawning one subagent per packet, then re-running the driver command. |
| **Task packet** | The only seam between driver and agent: files under `<OUT>/.dwwm/tasks/` for one unit of agent work (see packet files below), plus a row in the `tasks` table. |
| **Packet kind** | One of `plan`, `triage` (text-returning: answer in `<id>.result.json`) or `page`, `translate`, `patch` (file-writing: edit the named target file) — `dwwm/tasks.py:KIND_PLAN` … `KIND_PATCH`, grouped as `RESULT_KINDS` and `FILE_KINDS`. |
| **Packet files** | `<id>.json` metadata (id, kind, title, prompt_file, expected artefacts, attempt, issued_at); `<id>.prompt.md` the fully rendered prompt (mirrored to `.dwwm/logs/`); `<id>.result.json` the answer for result kinds (and the one-line `EDITED`/`NO_CHANGE` verdict for patch); `<id>.done.json` written last by the subagent; `<id>.orig` driver-side backup of a page being updated/translated, restored verbatim on failure. |
| **Done marker** | `<id>.done.json` containing `{"status": "ok"}` or `{"status": "error", "message": ...}`. An error counts as a failed attempt with the message as feedback — the role a non-zero agent exit code would play. |
| **Exit code 3 / `EXIT_PENDING`** | "Packets pending": the driver prints the pending set as JSON on stdout and stops (`dwwm/tasks.py:EXIT_PENDING = 3`, raised as `TasksPending`). Also listable via `dwwm tasks --out DIR`; `--clear-stale` abandons outstanding packets so they are re-issued fresh. |
| **Attempt** | One issuance of a packet for a task/page. Attempts are counted when a packet is **issued**, matching the `pages.attempts` bookkeeping; task ids are unique per attempt (e.g. `page-11.2-a1`). |
| **Packet status** | `tasks.status` lifecycle: `pending` → `ready` (done marker seen by `poll`) → `consumed` (driver has processed the result). |
| **Pinned snapshot** | The detached `git worktree` at the target commit under `OUT/.dwwm/worktree` that scan/plan/generate/update actually read, so the wiki documents exactly one commit even while the real repo moves. `--at <SHA>` pins explicitly; default is HEAD at command start. It stays in place while packets are pending and is removed when the command finishes. |
| **Page tree / structure.json** | The numbered plan produced by the plan packet: `N-Section.md` → `N-Section/N.M-Topic.md`, depth ≤ 3, with a source-file list per page. Persisted into the `pages` and `page_sources` tables; an unusable answer twice falls back to a deterministic per-directory plan. |
| **Page kind** | `pages.kind`: `section` (overview with child links), `leaf` (single-topic deep-dive), or `index`. Section and leaf pages must each contain a Mermaid diagram. |
| **Page status** | `pages.status`, default `pending`; `done` is the only status verify accepts, and failed/skipped pages are reported by status. |
| **`page_sources`** | Coverage map: which repo files each page actually covers, parsed from the page's `&lt;details&gt;` source block after writing. It is the authoritative input for incremental update — a changed file dirties the pages whose sources include it. |
| **Dirty (page)** | A page selected for regeneration because a source file changed, triage judged it related, or it is new code needing a new page. |
| **Triage** | The update-time agent judgement (`update_triage.md` packet) of which existing pages a code change affects beyond direct `page_sources` hits; dependency depth (`--dep-depth`, Go reverse imports) supplies candidates as hints, not auto-regeneration. |
| **Patch vs rewrite** | Update modes for an existing page: patch edits in place from a bounded `git diff` since the page footer's commit, leaving unaffected text byte-for-byte; rewrite regenerates the page in full (forced by `--rewrite`, another language, structural breakage, or a failed patch). A failed attempt always restores the original. |
| **Carryover** | On re-plan (`plan`, `run`, `update --full`), existing pages that were only renumbered are moved, not regenerated. Update itself never re-plans and never renumbers; new pages get the next free number. |
| **Circuit breaker** | Generation guard: three consecutive terminal page failures abort the run (`ABORTED: circuit breaker`), and the baseline SHA is not advanced, so failed/skipped pages are re-dirtied next time. |
| **State DB / `wiki.db`** | SQLite store at `<OUT>/.dwwm/wiki.db`: file index, dependency edges, page tree, coverage, key/value state, run history, and the task-packet ledger (`dwwm/db.py:SCHEMA`). |
| **Sidecar (`wiki.db.b64`)** | Base64 text encoding of `wiki.db`, the form in which state is committed into the target repository. Opening a wiki restores `wiki.db` from the sidecar when only the sidecar is present; closing the connection re-encodes it. A corrupt sidecar raises `SidecarError` rather than silently reinitialising state. |
| **`files` / `deps`** | Scan index tables: per-file path, language, SHA-256, byte/line counts; and dependency edges (`src` → `dst`). Go repos get a real import graph; other languages fall back to file-level change mapping. Test code (Go `*_test.go`) is never indexed. |
| **`state` table** | Key/value store for run-to-run facts such as `repo_root`, the wiki's current language, and the last generated SHA baseline that update diffs against. |
| **`lang` / `title_lang`** | Per-page language columns: language of the content on disk and of the stored title; `NULL` reads as `en` (`dwwm/db.py:page_lang`). File names are always English ASCII whatever the content language. |
| **Conventions** | The authoring rules (`prompts/<lang>/conventions.md`) prefixed to every rendered prompt: output language, `&lt;details&gt;` source block, mandatory Mermaid flow, relative cross-page links, no fabrication. See [10 Prompt Templates](10-Prompt-Templates.md). |
| **Blob base** | The `https://github.com/<owner>/<repo>/blob/<sha>` prefix used for `&lt;details&gt;` source links, pinning citations to the documented commit. |
| **Verify** | Mechanical whole-tree audit (structure, links, coverage, index, Mermaid parse) returning a problem list; checks document structure, not factual accuracy. See [11 Verification and Mermaid](11-Verification-and-Mermaid.md). |

## Key data structures

The state vocabulary is the schema itself, `dwwm/db.py:SCHEMA`. The two tables a reader meets most are `pages` and `tasks`:

```sql
CREATE TABLE IF NOT EXISTS pages (
    id       TEXT PRIMARY KEY,
    title    TEXT NOT NULL,
    file     TEXT NOT NULL,
    parent   TEXT REFERENCES pages(id),
    kind     TEXT NOT NULL,
    status   TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    lang       TEXT,  -- language of the content on disk; NULL = 'en'
    title_lang TEXT   -- language `title` was written in; NULL = 'en'
);
```

- `id` is the dotted page number (`11`, `11.2`); `parent` links a leaf/section to its containing section, forming the tree.
- `file` is the output-relative Markdown path; `kind` and `status` carry the vocabularies defined above; `attempts` counts packet issuances for the page.

```sql
CREATE TABLE IF NOT EXISTS tasks (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    title       TEXT,
    status      TEXT NOT NULL DEFAULT 'pending',
    attempt     INTEGER NOT NULL DEFAULT 1,
    context     TEXT,
    done_status TEXT,
    error       TEXT,
    created_at  TEXT
);
```

- `id` is the packet id (unique per attempt, e.g. `page-11.2-a1`); `kind` is one of the five packet kinds; `status` walks `pending` → `ready` → `consumed`.
- `context` is JSON the issuing flow needs when the result is consumed later (the driver is stateless between invocations apart from this DB); `done_status`/`error` record the outcome from the done marker.

The remaining tables are `files` (path primary key, `lang`, `sha256`, `bytes`, `lines`), `deps` (`src`, `dst` primary-key pair, indexed on `dst` for reverse lookup), `page_sources` (`page_id`, `src` pair, indexed on `src` so a changed file finds its pages), `state` (`key`/`value`), and `runs` (autoincrement id, command kind, start/finish timestamps, JSON detail).

Packet kinds and the pending signal are constants in `dwwm/tasks.py`:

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
```

## Internal structure

Two naming conventions prevent most confusion. First, **ids are dotted numbers, files are numbered slugs**: page `11.2` is `11-Verification-and-Mermaid/11.2-Mermaid-Validation-Bridge.md`, and packet ids embed the page id and attempt (`page-11.2-a1`, `translate-11.2-a1`). Second, **everything driver-owned lives under `<OUT>/.dwwm/`** — `wiki.db`, `wiki.db.b64`, `structure.json`, `tasks/`, `logs/`, `progress.json`, and the pinned `worktree/` — while everything outside it is the delivered wiki (pages plus the generated `README.md` index) that gets committed into the target repository. The `.dwwm` directory is excluded from indexing and from Mermaid validation for exactly that reason.

Language handling has one asymmetry worth remembering: `--lang` defaults to English only for a **new** wiki; afterwards the wiki keeps the language recorded in `wiki.db`, so omitting the flag never silently translates a Japanese wiki back. Switching language regenerates pages that need content updates and merely translates the rest in place, tracked per page via `lang`/`title_lang` so an interrupted switch finishes on the next run.

## Edge cases and invariants

- **The driver never runs an agent.** Any behaviour that looks like "the tool asked the AI" is a packet round-trip: issue, exit 3, orchestrator fulfils, re-run consumes. There are no sessions to resume and no per-task timeouts.
- **State is delivered, not derived.** Because `wiki.db.b64` travels inside the repository, a fresh clone can run incremental `update` immediately; conversely, deleting the sidecar loses the page tree, coverage map, and baselines, and the next run starts from a fresh plan.
- **Verify is structural only.** A clean verify proves pages exist, links resolve, coverage references are real, and diagrams parse — never that the prose is accurate. Deleted/renamed pages are reported, not auto-removed.
- **Attempts and failure are budgeted.** A page that fails validation is re-issued with the errors as feedback after the rest of the batch; only pages exhausting attempts are marked failed, and three consecutive terminal failures trip the circuit breaker without advancing the baseline.
- **Test code is invisible throughout.** Go `*_test.go` files are not indexed, never become page sources, do not dirty pages on update, and the conventions forbid subagents from reading or citing them; existing wikis are cleaned of test-file coverage on the next scan without regenerating the citing pages.

Sources:
- `README.md`
- `dwwm/db.py`
- `dwwm/tasks.py`

<sub>Generated by deepwiki-with-muse from `deepwiki-self` @ `79c847f06`</sub>
