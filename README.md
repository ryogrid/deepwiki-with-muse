# deepwiki-with-muse

A self-hosted [DeepWiki](https://deepwiki.com) clone: point it at a
repository on GitHub and it generates a tree of Markdown wiki pages — architecture
overviews, per-module deep-dives, and Mermaid flow/sequence/class diagrams —
that render directly on GitHub's web interface.

**Disclaimer: The amount of usage consumed by this tool — including
any usage quota, credits, or similar allowances — depends on the size
and complexity of the target codebase, and generating a wiki for a
large codebase may consume a substantial amount of usage. This tool
is provided "as is" and is used entirely at your own risk. The author
assumes no responsibility or liability whatsoever for any damages,
losses, costs, or other consequences arising from the use of this
tool.**

**Using this with Muse: [PROMPT.md](PROMPT.md) / [PROMPT_JA.md](PROMPT_JA.md)**
— you run this tool by asking Muse in chat; those files have copy-paste
request templates.

All documentation intelligence is delegated to AI subagents, driven by a
deterministic Python driver through a **task-packet protocol**: whenever
the driver needs agent work (planning the page tree, writing a page,
triaging an update), it writes a task packet under `<OUT>/.dwwm/tasks/`,
stops with **exit code 3**, and waits. An orchestrator — Muse, spawning
one fresh-context subagent per packet — fulfils the packets and re-runs
the command; the driver validates the results and either finishes
(exit 0) or stops again with the next batch of packets. State is
persisted in SQLite, so re-runs are incremental (only pages whose source
files changed are regenerated).

## Prerequisites

- Python 3.10+ (standard library only — no pip dependencies)
- GNU Make, git
- Optional: Node.js + npm, for the vendored Mermaid validator
  (`make mermaid-setup`). When installed, generation retries pages with
  invalid diagrams and `verify` fails on them; when absent, diagram checks
  degrade to "a ```mermaid fence exists".
- **Muse**: you run this tool by asking Muse in chat — see
  [PROMPT.md](PROMPT.md). Muse first clones this repository (or
  updates an existing clone) and runs the tool from that clone,
  driving the driver and spawning the subagents that fulfil the task
  packets; no coding-agent CLI is involved. The request templates in
  PROMPT.md write the wiki to the `deepwiki` directory at the target
  repository's root by default. Used through Muse, the finished
  wiki is delivered by committing that `deepwiki` directory and
  pushing it into the target repository — the pushed copy is the
  deliverable, and the files Muse writes in its local working copy
  along the way are only an intermediate step toward the push.

## Setup

```bash
python3 -m venv venv   # if not already present
make setup
```

## Quickstart

The target is always a repository on GitHub, given by its URL. Muse
clones it into its own workspace and runs the driver there — you never
specify a local path or a working directory. The commands below are
what Muse runs in its workspace (shown without the working-directory
option, which Muse manages itself):

```bash
# Full wiki generation (stops with exit code 3 while task packets are
# pending — Muse fulfils them and re-runs until it finishes)
make wiki REPO=https://github.com/owner/repo

# See what would be generated without any agent work
# (scans the repo and previews the queue from the deterministic fallback
# plan; the real run's planned tree usually has more pages)
./scripts/run_wiki.sh run --repo https://github.com/owner/repo --dry-run

# Later, after the repo changed: regenerate only affected pages
make update REPO=https://github.com/owner/repo

# Structural check of an existing wiki (no task packets)
make verify REPO=https://github.com/owner/repo

# List the currently pending task packets as JSON
./scripts/run_wiki.sh tasks
```

The finished wiki is always delivered by committing and pushing it
into the target repository under its `deepwiki/` directory; the files
in Muse's workspace are only an intermediate step toward that push.

`scripts/run_wiki.sh <subcommand>` and `python -m dwwm <subcommand>` are
equivalent to the Make targets and expose all flags. Note that `generate`
only works through an existing plan — on a fresh output directory it has
nothing to do, so start with `run` (or `scan` → `plan` → `generate`).

Muse must be granted access to the target repository first (GitHub
App repository selection), including write (push) access, and
committing or pushing the generated wiki needs the user's approval.

## How it works

```
scan → plan → generate → verify          (dwwm run / make wiki)
      update ←—————————————————          (incremental, make update)
```

1. **scan** — walks the repo (respecting `.git`/`vendor`/`node_modules`
   excludes plus `--exclude`, and only inside `--include` paths when
   given), hashes files, and builds a dependency edge set
   in `<OUT>/.dwwm/wiki.db` (SQLite). Go repos get a real import graph; other
   languages fall back to file-level change mapping. No task packets.
   **Test code is out of scope:** Go `*_test.go` files are never indexed,
   so they never become page sources, appear in the planning digest, or
   count as changes on `update`; the authoring conventions also tell
   subagents not to read or cite them. Existing wikis are cleaned up on
   the next scan (test files are dropped from the coverage map without
   regenerating the pages that cited them).
2. **plan** — one task packet turns a bounded repo digest into
   `structure.json`: a numbered page tree (`N-Section.md` →
   `N-Section/N.M-Topic.md`, depth ≤3) with a source-file list per page.
   The subagent returns the JSON as its answer; the driver validates and
   persists it. Falls back to a deterministic per-directory plan if the
   answer is unusable twice.
3. **generate** — pages are produced children-first, one task packet
   each, writing Markdown under `OUT`. Each page is validated (exists,
   `# Title`, `<details>` source block, balanced fences, ≥1 Mermaid
   diagram that parses under the real mermaid engine). A page that fails
   validation gets a **new packet with the validation errors as
   feedback** after the other pages of the batch; only pages that
   exhaust their attempts are marked failed, and three consecutive
   terminal failures trip a circuit breaker. `README.md` (the index) is
   regenerated deterministically at the end, and every page gets a
   footer stamped with the pinned commit SHA.
4. **update** — strictly incremental, never re-plans: diff the index
   (content hashes, honouring every exclude) since the last run, then
   regenerate only (a) pages whose recorded `page_sources` include a changed
   file, (b) pages a triage packet judges related, and (c) new pages for new
   code (appended with the next free number — existing pages are never
   renumbered). An interrupted run's leftovers are picked up next time.
   An existing page is **patched in place**: the subagent gets a bounded
   `git diff` from the commit in the page's footer and makes targeted edits
   only, leaving unaffected text byte-for-byte — far less writing than
   a rewrite. A page that is in another language or structurally broken, or
   whose patch fails validation, is rewritten instead; a failed attempt
   always restores the original file. The run summary reports `patched`,
   `patched_noop`, `rewritten` and `changed_lines`. Patches can let wording
   drift over many updates; `update --rewrite` rewrites the selected pages
   in full.
   Re-plans (`plan`, `run`, `update --full`) carry existing pages over:
   pages that were only renumbered are moved, not regenerated.
5. **verify** — every planned page exists, links resolve, fences balance,
   diagrams present, index consistent, and (when the vendored Node checker
   is installed) every Mermaid block parses under the real `mermaid` engine.
   Exit non-zero on problems.

### The task-packet loop

The driver never runs an agent itself. A packet is a pair of files in
`<OUT>/.dwwm/tasks/`:

- `<task_id>.json` — metadata: id, kind (`plan` | `page` | `translate` |
  `triage` | `patch`), title, prompt file, expected artefacts, attempt
  number;
- `<task_id>.prompt.md` — the fully rendered prompt for the subagent.

The orchestrator fulfils a packet by doing exactly what the prompt says:
for page/translate/patch packets, write or edit the named target file;
for plan/triage packets, write the answer JSON to
`<task_id>.result.json`; in both cases finish with
`<task_id>.done.json` (`{"status": "ok"}`, or
`{"status": "error", "message": ...}` — an error counts as a failed
attempt, with the message as feedback). Then it re-runs the same command.
Exit code **3** means "packets pending"; the pending set is printed as
JSON on stdout and is also available via `dwwm tasks --out DIR`
(`--clear-stale` abandons outstanding packets so the next command issues
them fresh). Subagents are always fresh-context: there are no sessions
to resume and no per-task timeouts.

### Snapshot pinning (`git worktree`)

`scan`/`plan`/`generate`/`update`/`run` never read the live work tree. They
create a detached worktree at the target commit under `OUT/.dwwm/worktree`
and point the task packets at it — so the wiki documents exactly one commit
even while the real repo keeps moving (e.g. an autonomous commit loop).
`--at <SHA>` pins an explicit commit; default is HEAD at command start.
The worktree is removed when the command finishes — except while packets
are pending (exit 3), when it stays in place for the subagents and the
next invocation re-pins at the same commit (stale ones are cleaned up on
the next run).

## Mermaid validation

GitHub renders ` ```mermaid ` blocks client-side with `mermaid.js`, so a
diagram can look fine in an editor yet fail on GitHub (e.g. `;` inside a
sequenceDiagram message, or actors named `loop`/`create`/`destroy` — all
reserved words). `tools/mermaid-validator/` runs `mermaid.parse()` inside
headless Chromium via Puppeteer — the same parse GitHub performs:

```bash
make mermaid-setup                    # one-time npm install
make mermaid-check PATHS=sample/goopg # == python -m dwwm mermaid-check <paths...>
```

The same check runs automatically inside `generate` (a page with a broken
diagram is rejected and retried with the parser error as feedback) and
`verify` (whole-tree check). If Node or the npm deps are missing, the check
is skipped silently — install with `make mermaid-setup` to enable it.

## Output

```
deepwiki/
├── README.md                # generated topic index
├── 1-Overview.md            # project overview + system diagram
├── 2-Core-Architecture.md   # section page (mermaid flowchart)
├── 2-Core-Architecture/
│   ├── 2.1-Parser.md        # leaf page (sequence/flow diagram)
│   └── ...
└── .dwwm/                   # state: wiki.db, wiki.db.b64, structure.json, tasks/, logs/, progress.json
```

This is the tree Muse commits into the target repository (under
`deepwiki/` by default, where it is excluded from indexing
automatically), and it renders on GitHub as-is.

**State delivery:** the wiki state database is part of this
delivered tree. It is carried inside the repository as
`.dwwm/wiki.db.b64` — a Base64 text encoding of the SQLite state
DB — and the driver handles it automatically: opening a wiki
restores `wiki.db` from the sidecar whenever only the sidecar is
present, and every finished run re-encodes the sidecar from the
final state. A delivered wiki therefore always includes its
complete state, ready for the next incremental `update`.

## Output language

`--lang en|ja` (on `plan` / `generate` / `run` / `update`) selects the language of the generated wiki.
English is the default for a new wiki; when `--lang` is omitted later, the
wiki keeps the language it was last generated in (recorded in `wiki.db`),
so a Japanese wiki is never silently translated back.

- **Prompts are per language**: `prompts/en/` and `prompts/ja/` (written in
  Japanese). Every task packet — planning, pages, update triage, translation
  — uses the set for the target language.
- **File names are always English** (ASCII kebab-case slugs), whatever the
  language. Titles, prose, headings and diagram labels follow `--lang`;
  code, identifiers, paths and citations are never translated. The
  planner's `file` paths are validated as ASCII, and new pages added by
  `update` use the triage subagent's English `slug`.
- **Switching language** (e.g. `update --lang ja` on an English wiki):
  pages that need a content update (changed sources, triage-related, new)
  are regenerated in the new language; every other page is only
  **translated** in place (`prompts/<lang>/translate_page.md` — no code
  re-research, same structure, links and footer). The `README.md` index is
  re-rendered in the new language. `generate`/`run` behave the same way.
  The language of each page is tracked, so an interrupted switch is
  finished by the next run.

## Source scope

`--include PATH` (on `scan` / `run`, repeatable) limits the wiki to some
files or directories of the repository, given relative to its root:

```bash
./scripts/run_wiki.sh run --repo https://github.com/owner/repo \
    --include src --include scripts --include Makefile
# or: make wiki REPO=... EXTRA="--include src --include scripts"
```

- **Only these paths are used.** Files outside them are not indexed, never
  become page sources, stay out of the planning digest (including the README
  and manifests such as `go.mod`) and do not count as changes on `update`.
  Built-in and `--exclude` excludes still apply inside the scope.
- **Subagents are told to stay inside.** The snapshot on disk is still the
  whole commit, so the scope is a rule in every planning, page and triage
  packet (`prompts/<lang>/scope.md`), not a file-system barrier. A page whose
  source block or GitHub links name a file outside is rejected and retried,
  and `verify` reports one.
- **The scope is remembered** in the wiki state. `update`, and `run` without
  `--include`, keep to it; there is nothing to repeat.
- **Changing it:** `run --include ...` with the new list replaces the old
  one, and `run --include .` goes back to the whole repository. The page tree
  is re-planned, pages that name files outside the new scope are
  regenerated, and the others are carried over. `update` does not take the
  option.
- A path that is not in the repository, or holds no indexable file, is an
  error. If a remembered path disappears later, the run only warns.
- For Go repositories the driver still reads the module name from `go.mod` to
  match imports between files in scope.

## Configuration

Flags:

| Setting | Default | Meaning |
|---|---|---|
| `--at` | HEAD | pin the documented commit (detached worktree) |
| `--reset` | off | `generate`: mark all pages pending — full regen on the existing plan |
| `--max-pages` | 120 | breadth-first cap on generated pages (0 = unlimited) |
| `--rewrite` | off | `update`: rewrite selected pages in full instead of patching them in place |
| `--dep-depth` | 1 | Go reverse-import depth for update triage candidates (hints, not auto-regenerated) |
| `--lang` | `en` (new wiki) / the wiki's current language | output language: `en` \| `ja`. File names are always English. See [Output language](#output-language) |
| `--exclude` | built-ins | extra dir names to skip, repeatable; applied at scan time (`scan` / `run`) and reused by `update` |
| `--include` | whole repository / the wiki's current scope | limit the wiki to these files or directories, repeatable (`scan` / `run`); kept by every later command. See [Source scope](#source-scope) |

## Testing

```bash
make test    # unit/integration tests; task packets are fulfilled by a
             # scripted packet responder (tests/fake_responder.py)
make lint
```

## Known limitations

- Import-level dirty propagation is Go-only; other languages map changed
  files directly to pages.
- `verify` checks document structure, not factual accuracy.
- Deleted/renamed pages are reported, not auto-removed.
- No agent session resume between pages (by design — fresh context per task).
