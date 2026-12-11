# Verification and Mermaid
<details>
<summary>Relevant source files</summary>

- [`dwwm/mermaid.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/mermaid.py)
- [`dwwm/verify.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/verify.py)
- [`tools/mermaid-validator/validate.mjs`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/tools/mermaid-validator/validate.mjs)

</details>

Verification is the mechanical backstop for everything the prompt conventions ask the writing agent to do: after pages are generated, `dwwm/verify.py:verify` checks the wiki tree against the state DB — planned pages exist and are `done`, links resolve and stay relative, source references point at real files, the README index is complete, and every section/leaf page carries a Mermaid diagram — while `dwwm/mermaid.py` bridges to a vendored Node script, `tools/mermaid-validator/validate.mjs`, that parses each diagram with the real mermaid.js engine in headless Chromium, the same parse GitHub performs when rendering. Data enters as the output directory plus the `wiki.db` connection (page rows, the pinned scan's `files` table, `page_sources` coverage, and the `repo_root` state value) and leaves as a list of problem strings that the CLI turns into `FAIL:` lines and exit code 1, or `verify: OK`. Nothing here judges prose accuracy; structure, links, coverage, and diagram syntax are the whole remit.

The subsystem is deliberately split across a process and language boundary. The Python side owns all policy — what counts as a problem, when checking is skipped, how errors are formatted — and treats the Node validator as an optional oracle: if Node or the vendored `node_modules` are missing, diagram parsing is silently skipped and the rest of verification proceeds, so the pipeline never hard-depends on a Node install. The same bridge also serves per-page validation during generation and the standalone `mermaid-check` command.

## Components

- [11.1 Wiki Consistency Checks](11-Verification-and-Mermaid/11.1-Wiki-Consistency-Checks.md) — `dwwm/verify.py:verify` and `_check_file`, plus the generator's per-page `validate_page`: the five whole-tree checks and their link/coverage rules.
- [11.2 Mermaid Validation Bridge](11-Verification-and-Mermaid/11.2-Mermaid-Validation-Bridge.md) — `dwwm/mermaid.py:available` and `check_files`: subprocess invocation, JSON report parsing, and the fail-silent failure table; also the `mermaid-check` CLI command.
- [11.3 Headless Chromium Validator](11-Verification-and-Mermaid/11.3-Headless-Chromium-Validator.md) — `tools/mermaid-validator/validate.mjs`: file collection, fence extraction, Puppeteer launch, and sequential `mermaid.parse` in the page.

## Subsystem diagram

```mermaid
flowchart TD
    CLI["dwwm/cli.py main()"] -->|"verify / run / update"| V["dwwm/verify.py verify()"]
    CLI -->|"mermaid-check"| MC["dwwm/cli.py _mermaid_check()"]
    GEN["dwwm/generator.py validate_page()"] --> B["dwwm/mermaid.py check_files()"]
    V --> DB["wiki.db pages, files, page_sources, state"]
    V --> PAGES["output .md pages + README.md"]
    V --> B
    MC --> B
    B -->|"node validate.mjs --json paths, 300s timeout"| NODE["tools/mermaid-validator/validate.mjs"]
    NODE --> CHROME["headless Chromium via puppeteer"]
    CHROME --> MM["vendored mermaid.min.js mermaid.parse()"]
    NODE -->|"JSON errors on stdout"| B
    B -->|"error dicts or empty list"| V
    V -->|"problems list"| CLI
```

## Data flow

1. The CLI finishes `run`/`update`, or is invoked as `verify`, and calls `dwwm/verify.py:verify(out, db)`. The standalone `mermaid-check` command skips the DB entirely and goes straight to the bridge.
2. `verify` loads page rows via `all_pages`, the pinned file set from the `files` table, and `repo_root` from DB state, then runs five accumulating checks: page existence/status with per-file structure via `_check_file`; README index completeness; `page_sources` coverage against the live-repo-or-pinned-scan union; Mermaid fence presence on section/leaf pages; and finally the real diagram parse.
3. For the parse, `verify` collects every `.md` under the output directory outside `.dwwm/` and calls `dwwm/mermaid.py:check_files`, which probes `available()` (Node on PATH, script present, `node_modules/mermaid` installed) and either returns `[]` immediately or spawns `node validate.mjs --json <paths...>` with a 300-second timeout.
4. `validate.mjs` collects the files, extracts ` ```mermaid ` blocks with opening-fence line numbers, launches one headless Chromium, injects the vendored mermaid bundle, and parses each diagram sequentially with `mermaid.parse`, then prints a single-line JSON report and exits 1 if any diagram failed.
5. The bridge parses the last stdout line as JSON and returns its `errors` list — or `[]` on spawn failure/timeout, or one synthetic crash dict when stdout is not JSON. `verify` reformats each error as `<page>:<line>: mermaid parse error — <message>` and appends it to the problem list.
6. The CLI prints the problems (`FAIL:` for standalone `verify`) and exits 1, or prints `verify: OK`. During generation the same bridge is called per page from `validate_page`, where a parse error becomes retry feedback for the writing agent instead of a final failure.

## Shared data types

The subsystem's vocabulary is two plain shapes; there are no record classes.

The Mermaid error dict, produced by `validate.mjs`, passed through `dwwm/mermaid.py:check_files` unmodified, and consumed by both `verify` and the generator:

```python
{"file": str, "line": int, "error": str}
```

- `file` — absolute path of the Markdown file (empty string in the bridge's synthetic crash dict).
- `line` — 1-based line of the opening ` ```mermaid ` fence.
- `error` — mermaid.js parse message, truncated to 200 characters by the validator and to 160 by Python callers when formatting.

The bridge entry points in `dwwm/mermaid.py`:

```python
TOOLS_DIR = Path(__file__).resolve().parent.parent / "tools" / "mermaid-validator"
SCRIPT = TOOLS_DIR / "validate.mjs"

def available() -> bool:
    """True when node + vendored deps (mermaid, puppeteer) are installed."""

def check_files(paths: list[Path], timeout: int = 300) -> list[dict]:
    """Return [{'file': str, 'line': int, 'error': str}] for broken diagrams."""
```

And the whole-tree entry point in `dwwm/verify.py`:

```python
def verify(out_dir: str | Path, db: sqlite3.Connection) -> list[str]:
    """Return a list of problems (empty = clean)."""
```

Problem strings are preformatted for direct printing, prefixed with the page id or file name (for example `11.2: missing file ...`, `page 10: source file ... missing from repo`, `index missing link to ...`), so callers need no further interpretation.

## Key design decisions

- **Real parser, not a linter.** Diagram validity is decided by mermaid.js itself inside Chromium, matching GitHub's rendering, because the grammar's failure modes (reserved words, label quoting, semicolons) are impractical to reimplement. The cost — a Node/Puppeteer/Chromium dependency — is contained by making the whole check optional.
- **Fail-silent by default, fail-loud on request.** Pipeline callers cannot distinguish "validator absent" from "diagrams valid"; only the explicit `mermaid-check` command errors out (exit 2) when the validator is missing. A validator that runs but crashes is the one middle case, surfaced as a synthetic error so a broken install is visible rather than silently disabling checks forever.
- **Accumulate, never fail fast.** `verify` runs all five checks and reports every problem in one pass, so a fixing agent or human sees the full defect list per run instead of iterating one error at a time.
- **Live repo OR pinned scan counts as existing.** Source-link and coverage checks union the current repository with the `files` table from the pinned snapshot the pages were written against, avoiding false positives for files deleted after the pinned commit while still catching references that exist in neither.
- **Same rules at write time and at verify time.** The generator's `validate_page` shares `is_wiki_url_link` and the link/fence/diagram rules with `verify`, so pages are held to the final standard as they are written and retries get the same error strings verify would print. See [7 Page Generation](7-Page-Generation.md) for the retry loop and [10 Prompt Templates](10-Prompt-Templates.md) for the conventions being enforced.

Sources:
- `dwwm/mermaid.py`
- `dwwm/verify.py`
- `tools/mermaid-validator/validate.mjs`

<sub>Generated by deepwiki-with-muse from `deepwiki-self` @ `79c847f06`</sub>
