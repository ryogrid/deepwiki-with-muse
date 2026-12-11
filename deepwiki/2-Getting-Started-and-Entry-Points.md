# Getting Started and Entry Points
<details>
<summary>Relevant source files</summary>

- [`Makefile`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/Makefile)
- [`README.md`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/README.md)
- [`dwwm/cli.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/cli.py)
- [`scripts/run_wiki.sh`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/scripts/run_wiki.sh)

</details>

This section covers every way work enters the tool. There are three
layers, aimed at three different callers: the user, who asks Muse in
chat using the copy-paste templates in `PROMPT.md` / `PROMPT_JA.md`;
the orchestrator (Muse itself), which runs the driver through the
`Makefile` targets or `scripts/run_wiki.sh`; and the driver proper,
`dwwm/cli.py:main`, whose eight subcommands are the real interface.
Control flows inward through those layers — a chat request becomes a
driver invocation, which becomes subsystem calls — and flows back out
as exit codes and JSON on stdout, most importantly exit code 3 with the
list of pending task packets that the orchestrator must fulfil before
re-running the same command.

The intended operating model shapes all three layers: the target is
always a GitHub repository identified by URL, Muse clones both this
tool and the target into its own workspace, and the finished wiki is
delivered by committing and pushing the `deepwiki/` directory into the
target repository. The user never specifies a local path or a working
directory.

## Components

- [2.1 CLI Commands and Options](2-Getting-Started-and-Entry-Points/2.1-CLI-Commands-and-Options.md) — the eight `dwwm` subcommands, their shared and per-command options, runtime preparation (clone resolution, sticky language, worktree pinning), and the exit-code contract.
- [2.2 Makefile and Wrapper Script](2-Getting-Started-and-Entry-Points/2.2-Makefile-and-Wrapper-Script.md) — `make wiki`/`update`/`verify`/… targets parameterized by `REPO`/`OUT`/`EXTRA`, venv setup and housekeeping, and the cwd-independent `scripts/run_wiki.sh` launcher.
- [2.3 Request Templates for Muse](2-Getting-Started-and-Entry-Points/2.3-Request-Templates-for-Muse.md) — the English/Japanese chat templates for generate, update, and verify, their prerequisites, and the delivery-by-push contract.

## Subsystem diagram

```mermaid
flowchart TD
    User["User in chat"] -->|"PROMPT.md / PROMPT_JA.md template"| Muse["Muse orchestrator"]
    Muse -->|"make wiki REPO=URL"| Make["Makefile targets"]
    Muse -->|"scripts/run_wiki.sh run ..."| Wrap["scripts/run_wiki.sh"]
    Make -->|"venv/bin/python -m dwwm"| CLI["dwwm/cli.py: main"]
    Wrap -->|"PYTHONPATH=ROOT, exec python -m dwwm"| CLI
    CLI -->|"scan / plan / generate / update / verify"| Pipe["Pipeline subsystems"]
    CLI -->|"tasks: list or clear packets"| Tasks["dwwm/tasks.py"]
    CLI -->|"mermaid-check"| Mermaid["dwwm/mermaid.py"]
    Pipe -->|"task packets, exit 3"| Muse
    Muse -->|"one subagent per packet"| Sub["Subagents"]
    Sub -->|"pages / result JSON / done.json"| Pipe
    Muse -->|"commit + push deepwiki/"| Target["Target repository on GitHub"]
```

## Data flow

1. The user pastes a template naming the target repository URL, the
   `Output:` directory (default `deepwiki`), the language (generation
   only), and any `Optional:` instructions such as folders to exclude.
2. Muse clones this tool (or pulls the latest version) and the target
   repository into its workspace, then invokes the driver — typically
   `make wiki REPO=https://github.com/owner/repo`, equivalently
   `./scripts/run_wiki.sh run --repo … --out …`.
3. `dwwm/cli.py:main` opens the state store under the output directory,
   materializes a clone URL under `OUT/.dwwm/src-clone` if needed,
   resolves the sticky output language, and pins the source tree to one
   commit in a detached worktree at `OUT/.dwwm/worktree`.
4. The dispatched subsystem runs until it needs agent work; then the
   driver writes task packets under `OUT/.dwwm/tasks/`, prints them as
   JSON, and exits 3, keeping the pinned worktree in place.
5. Muse spawns one fresh-context subagent per packet; each writes its
   page file or result JSON and finishes with a `.done.json` marker.
   Muse re-runs the identical command, which validates the results and
   either issues the next batch or finishes (exit 0, or 1/2 on
   verification/planning problems).
6. On completion Muse commits the output directory — Markdown pages
   plus the `.dwwm/` state, including `wiki.db.b64` — and pushes it to
   the target repository, reporting the page count and any failures.

## Shared data types

The entry points share one vocabulary: the subcommand names and the
exit-code contract. The load-bearing constant is the packet-pending
code, defined in the packet layer and returned by `dwwm/cli.py:main`:

```python
EXIT_PENDING = 3
```

(`dwwm/tasks.py:EXIT_PENDING`.) Exit 3 means "task packets are waiting
under `OUT/.dwwm/tasks/`; fulfil them and re-run the same command" —
the Makefile header and the request templates both spell this out,
because every layer above the driver must treat 3 as a normal
intermediate stop rather than a failure. The other codes are 0
(finished), 1 (verification problems), and 2 (usage, clone, language,
or planning errors).

The shared options are defined once in `dwwm/cli.py:_common` and reused
by every repository-touching subcommand: `--repo` (local path or clone
URL), `--out`, repeatable `--exclude`, `--at` for commit pinning, and
`--lang` for the wiki language. The Makefile mirrors them as the
`REPO` / `OUT` / `EXTRA` variables, with anything beyond the first two
passed through `EXTRA`; the wrapper script forwards its arguments to
the driver verbatim.

## Key design decisions

- **Chat-first, CLI-second.** The supported user interface is asking
  Muse with a template; the Makefile and CLI exist for the
  orchestrator. That is why the templates fix clone locations,
  reporting, and delivery, and why the driver speaks JSON on stdout.
- **Delivery is by push.** Pages written in Muse's workspace are only
  staging; the deliverable is the pushed `deepwiki/` directory in the
  target repository, state sidecar included, so the next update can
  start from it.
- **One driver, three spellings.** `make` targets, `scripts/run_wiki.sh`,
  and `python -m dwwm` are equivalent; the wrapper exists so the driver
  can be invoked from any cwd with paths resolved against the caller,
  while Make targets assume the tool's own checkout and its venv.
- **No dependencies to install.** The driver is Python 3.10+ standard
  library only (`requirements.txt` is a documented no-op), so
  `make setup` merely creates the venv and checks `sqlite3`; the only
  optional extra is the Node-based Mermaid validator.
- **Fail fast at the boundary.** A missing `REPO` stops Make before the
  driver starts; an unresolvable `--at`, a failed clone, or an
  unsupported recorded wiki language exits 2 before any dispatch —
  the wiki is never silently re-translated or documented from the
  wrong snapshot.

Sources:
- `Makefile`
- `README.md`
- `dwwm/cli.py`
- `scripts/run_wiki.sh`

<sub>Generated by deepwiki-with-muse from `deepwiki-self` @ `79c847f06`</sub>
