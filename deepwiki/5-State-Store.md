# State Store

<details>
<summary>Relevant source files</summary>

- [`dwwm/db.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/db.py)

</details>

The state store is the pipeline's memory between driver invocations. Because agent work is exchanged as task packets and the driver stops (exit code 3) while packets are outstanding, every stage — scan, plan, generate, update, verify — must be able to reconstruct where it left off from disk alone. That memory is a single SQLite database, `wiki.db`, living in `<out>/.dwwm/` next to the generated pages, implemented entirely in `dwwm/db.py`. It holds the file index, the page tree with its page→source coverage map, the task-packet ledger, a key/value table of resumable pipeline state, and an append-only run history.

Data enters through `dwwm/db.py:open_db`, which every command calls once: it creates the `.dwwm/` directory, restores `wiki.db` from its Base64 sidecar when only the sidecar is present, connects in WAL mode with foreign keys on, and applies the schema plus migrations. Control leaves through the connection's `close()`, which checkpoints the WAL and rewrites the sidecar `wiki.db.b64` — the text form in which the state is committed into a repository and delivered with the wiki. Between open and close, the other subsystems (`indexer`, `planner`, `generator`, `updater`, `tasks`, `verify`) read and write the tables directly over the shared connection, using the small accessor layer in `db.py` for the common cases.

## Components

- [5.1 SQLite Schema](5-State-Store/5.1-SQLite-Schema.md) — the seven tables (`files`, `deps`, `pages`, `page_sources`, `state`, `runs`, `tasks`), their keys, indexes, and what each column means.
- [5.2 Base64 Sidecar Persistence](5-State-Store/5.2-Base64-Sidecar-Persistence.md) — how `wiki.db.b64` is restored on open and rewritten on close, validation, atomic rename, and failure behaviour.
- [5.3 State Keys, Pages and Run History](5-State-Store/5.3-State-Keys-Pages-and-Run-History.md) — the accessor functions, the state keys the pipeline actually uses, language-column conventions, and the run-history audit trail.

## Subsystem diagram

```mermaid
flowchart TD
    CLI["dwwm/cli.py main"] -->|"open_db(out)"| Open["db.py open_db"]
    Sidecar[("wiki.db.b64 sidecar")] -->|"_restore_sidecar when wiki.db absent"| Open
    Open --> Conn["db.py _Connection (WAL, foreign_keys=ON)"]
    Conn --> DB[("wiki.db: files, deps, pages, page_sources, state, runs, tasks")]
    Indexer["dwwm/indexer.py"] -->|"writes files, deps, last_scanned_sha"| DB
    Planner["dwwm/planner.py"] -->|"writes pages, page_sources, flow state"| DB
    Generator["dwwm/generator.py"] -->|"reads pages, updates status and attempts"| DB
    Updater["dwwm/updater.py"] -->|"diffs page_sources, writes pending state"| DB
    Tasks["dwwm/tasks.py"] -->|"task-packet ledger"| DB
    Verify["dwwm/verify.py"] -->|"reads pages, page_sources, repo_root"| DB
    CLI -->|"record_run, then close"| Conn
    Conn -->|"wal_checkpoint, close, save_sidecar"| Sidecar
```

## Data flow

1. **Open.** `dwwm/db.py:open_db` creates `<out>/.dwwm/` and its `logs/` subdirectory, calls `_restore_sidecar` to materialise `wiki.db` from `wiki.db.b64` if the binary file is missing, then connects with the `_Connection` factory, sets `PRAGMA foreign_keys=ON` and `PRAGMA journal_mode=WAL`, executes the `SCHEMA` script (`CREATE TABLE IF NOT EXISTS` throughout, so it is a no-op on an existing database), and runs `_migrate` to add the language columns to databases created by older versions.
2. **Resume detection.** The CLI reads the flow keys (`plan_flow`, `gen_flow`, `triage_flow`, `run_flow`, `update_flow`) and `pinned_sha` via `dwwm/db.py:get_state`. Surviving flow state or unconsumed packets mean the command is resuming a packet loop, and the worktree is re-pinned at the stored commit so the whole run documents one snapshot.
3. **Stage work.** Each subsystem writes its own tables over the shared connection: the indexer replaces `files`/`deps` and records `last_scanned_sha`; the planner replaces `pages`/`page_sources`; the generator flips page `status`/`attempts` as packets complete; the updater diffs `page_sources` against changed files and persists `pending_changes`/`pending_feedback`; the task layer maintains the `tasks` ledger. Single-row state writes go through `dwwm/db.py:set_state`, which commits immediately.
4. **Teardown.** In a `finally` block the CLI calls `dwwm/db.py:record_run` with the subcommand, UTC timestamps, and the argument dict plus exit code as JSON, then closes the store. `_Connection.close` checkpoints the WAL (`PRAGMA wal_checkpoint(TRUNCATE)`), closes, and calls `save_sidecar` to re-encode the final DB bytes into `wiki.db.b64`. A failure in that last step degrades to a stderr warning and never changes the command's exit code.

## Shared data types

The subsystem's vocabulary is the schema itself; the three shapes a reader needs before the child pages are the page row, the key/value row, and the connection object that binds the DB to its sidecar.

`dwwm/db.py:SCHEMA` — the `pages` table (full schema in [5.1 SQLite Schema](5-State-Store/5.1-SQLite-Schema.md)):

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

`id` is the dotted page number (`"5.3"`), `file` the Markdown path it renders to, `parent` the tree edge, `kind` section versus leaf, and `status`/`attempts` the generation ledger. `lang` and `title_lang` track the language of the on-disk content and of the stored title separately; NULL reads as `'en'` (`dwwm/db.py:page_lang`) because wikis predating these columns were all English. `all_pages` returns these rows as dicts with exactly these field names.

`dwwm/db.py:SCHEMA` — the `state` table:

```sql
CREATE TABLE IF NOT EXISTS state (
    key   TEXT PRIMARY KEY,
    value TEXT
);
```

Plain TEXT values with per-key encodings: SHAs, language codes and paths stored raw; flow state, change sets and exclude lists stored as JSON documents that readers parse tolerantly, falling back to defaults on missing or corrupt values. Deleting a key is how state is cleared.

`dwwm/db.py:_Connection` (line 152) — the connection subclass every caller actually holds:

```python
class _Connection(sqlite3.Connection):
    """A state-DB connection that refreshes the Base64 sidecar when
    closed: checkpoint the WAL, close, then encode the final DB
    bytes. `state_dir` is set by open_db and cleared by the first
    close(), which makes close() explicitly idempotent."""

    state_dir: Path | None = None
```

The one field, `state_dir`, is set by `open_db` and taken-and-cleared by the first `close()`, which makes close idempotent and guarantees the sidecar is written at most once per connection, from the final checkpointed bytes. Constants naming the on-disk layout sit at module level: `STATE_DIR = ".dwwm"`, `DB_FILE = "wiki.db"`, `SIDECAR_FILE = "wiki.db.b64"`.

## Key design decisions

- **The sidecar is the delivery format, the DB file is a working copy.** `wiki.db` is binary and effectively disposable; `wiki.db.b64` is what gets committed with the wiki and restored from on a fresh clone. A corrupt sidecar on open is a hard error (`SidecarError`) rather than a silent reset, because silently reinitialising would discard the page tree and packet ledger it carries.
- **Durability is per-write, not per-command.** `set_state` and `record_run` commit immediately, and bulk writers commit at their own boundaries. The driver routinely exits with work outstanding, so nothing may live only in an open transaction.
- **One driver process per wiki.** There is no locking beyond SQLite's own and the deterministic temp-file names used for atomic sidecar writes; parallelism happens in the external agents executing task packets, never in concurrent drivers.
- **Schema evolution is additive and lazy.** `CREATE TABLE IF NOT EXISTS` plus `_migrate`'s add-column-if-missing, combined with NULL-means-English, lets state written by older versions — including sidecars committed months earlier — open without a conversion step.
- **The accessor layer is a convenience, not a gatekeeper.** Subsystems issue their own SQL against the shared connection for bulk work; `db.py` provides the common single-row and whole-table reads (`get_state`, `set_state`, `all_pages`, `page_sources`, `record_run`) with the invariants (commit-on-write, test-file filtering, language normalisation) baked in.

Neighbouring subsystems: [3 Pipeline Architecture](3-Pipeline-Architecture.md) for how the stages sequence around the store, [4 Indexing and Git Integration](4-Indexing-and-Git-Integration.md) for the `files`/`deps` writers, and [8 Incremental Update](8-Incremental-Update.md) for the main consumer of `page_sources` and the SHA baselines.

Sources:
- `dwwm/db.py`

<sub>Generated by deepwiki-with-muse from `deepwiki-self` @ `79c847f06`</sub>
