# Prompt Templates
<details>
<summary>Relevant source files</summary>

- [`dwwm/planner.py`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/dwwm/planner.py)
- [`prompts/en/conventions.md`](https://github.com/ryogrid/deepwiki-with-muse/blob/79c847f066e6783898b8d4f2736a5d645bbf6444/prompts/en/conventions.md)

</details>

Every agent task in dwwm is driven by a Markdown prompt template stored under `prompts/<lang>/`, rendered by `dwwm/planner.py:render_template` and handed to the agent as a task packet. The templates are data, not code: the Python side only selects a template by name, prepends that language's authoring conventions, and substitutes `{placeholder}` values from a context dict. Control enters from the planner, generator, and updater, each of which picks the template matching the work it needs (plan a page tree, write a page, triage an update, translate a page); the rendered string leaves this subsystem as the `prompt` argument to `tasks.issue`, which writes it to `<out>/.dwwm/tasks/<id>.prompt.md` for the orchestrating agent to fulfil.

Two languages ship today — `prompts/en/` and `prompts/ja/` — each containing the same nine files: the conventions pair `conventions.md` and `conventions_translate.md`, plus seven task templates — `plan_structure.md`, `page_section.md`, `page_leaf.md`, `update_triage.md`, `update_page.md`, `update_patch.md`, and `translate_page.md`. Keeping the prompt text in versioned Markdown files means the instructions given to the agent can be reviewed and diffed like any other source, and a new output language is added by translating the directory and registering the code in `LANG_NAMES`.

## Components

- [10.1 Authoring Conventions](10-Prompt-Templates/10.1-Authoring-Conventions.md) — the non-negotiable rules in `conventions.md` (and its translation variant) that prefix every rendered prompt.
- [10.2 Planning and Page Prompts](10-Prompt-Templates/10.2-Planning-and-Page-Prompts.md) — `plan_structure.md`, `page_section.md`, and `page_leaf.md`: asking for the page tree and for section/leaf page bodies.
- [10.3 Update and Triage Prompts](10-Prompt-Templates/10.3-Update-and-Triage-Prompts.md) — `update_triage.md`, `update_page.md`, and `update_patch.md`: deciding which pages a code change affects and rewriting or patching them.
- [10.4 Translation Prompts](10-Prompt-Templates/10.4-Translation-Prompts.md) — `translate_page.md` with `conventions_translate.md`: re-rendering an existing page in another language.
- [10.5 Template Rendering and Languages](10-Prompt-Templates/10.5-Template-Rendering-and-Languages.md) — `render_template`, `_SafeDict`, `PROMPTS_DIR`, and `LANG_NAMES`: how a template name plus context becomes a prompt string.

## Subsystem diagram

```mermaid
flowchart TD
    CLI["dwwm/cli.py main()"] -->|"lang"| PLAN["dwwm/planner.py plan()"]
    CLI --> GEN["dwwm/generator.py _issue_packet()"]
    CLI --> UPD["dwwm/updater.py update()"]
    PLAN --> RT["dwwm/planner.py render_template()"]
    GEN --> RT
    UPD --> RT
    RT --> CONV["prompts/lang/conventions.md"]
    RT --> TPL["prompts/lang/task template .md"]
    RT -->|"rendered prompt string"| ISSUE["dwwm/tasks.py issue()"]
    ISSUE --> PKT[".dwwm/tasks/id.prompt.md"]
    PKT --> AGENT["orchestrating agent / subagent"]
```

## Data flow

1. A caller decides what agent work it needs and builds a context dict of placeholder values — for example `dwwm/planner.py:plan` builds `ctx` from the repository digest before rendering `plan_structure.md`, and `dwwm/generator.py:_issue_packet` builds `ctx` via `_page_context` plus `repo`, `out`, `blob_base`, and `page_abs` entries.
2. The caller invokes `dwwm/planner.py:render_template(name, ctx, lang)`, optionally overriding the conventions file — translation passes `conventions="conventions_translate.md"`, everything else uses the default `conventions.md`.
3. `render_template` validates `lang` against `LANG_NAMES`, reads `prompts/<lang>/<conventions>` and `prompts/<lang>/<name>`, joins them with a `---` separator, and runs `str.format_map` with a `_SafeDict` that always supplies `lang_name` and leaves unknown `{placeholders}` literally in place instead of raising `KeyError`.
4. Callers may append run-specific text after rendering: the generator appends `_update_appendix(...)` for update/patch prompts and `_feedback_appendix(...)` when a previous attempt failed validation; the planner appends an "IMPORTANT: your previous response was not valid…" note on a plan retry.
5. The finished string is passed as `prompt=` to `dwwm/tasks.py:issue`, which writes the packet files and records the task as pending; the driver then stops with exit code 3 until the orchestrator fulfils the packet.

## Shared data types

There are no record types in this subsystem; the vocabulary is two module-level constants and one small dict subclass in `dwwm/planner.py`.

`dwwm/planner.py:PROMPTS_DIR` and `LANG_NAMES` (lines 12–14):

```python
# Prompt templates live per output language: prompts/<lang>/<name>.
PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"
LANG_NAMES = {"en": "English", "ja": "日本語"}
```

- `PROMPTS_DIR` anchors template lookup to the repository/package root (the parent of the `dwwm/` package), so rendering works regardless of the caller's working directory.
- `LANG_NAMES` is the registry of supported output languages: keys are the `--lang` codes accepted by the CLI, values are the human-readable names injected into every template as `{lang_name}`. A `lang` not in this dict makes `render_template` raise `ValueError`.

`dwwm/planner.py:_SafeDict` (lines 36–38):

```python
class _SafeDict(dict):
    def __missing__(self, key):
        return "{" + key + "}"
```

- Used as the mapping for `str.format_map`, it makes substitution total: a placeholder with no supplied value survives verbatim as `{key}` in the prompt rather than crashing rendering. This matters because the conventions text itself contains brace examples (such as `{blob_base}`) that are only filled when the caller supplies them.

The render entry point itself, `dwwm/planner.py:render_template` (lines 21–33):

```python
def render_template(name: str, ctx: dict,
                    lang: str = dbm.DEFAULT_LANG,
                    conventions: str = "conventions.md") -> str:
    """Render prompts/<lang>/<name> prefixed by that language's conventions
    file (`conventions`). `lang_name` is always available to the template."""
    if lang not in LANG_NAMES:
        raise ValueError(f"unsupported wiki language {lang!r}")
    base = PROMPTS_DIR / lang
    tpl = (base / name).read_text()
    conventions = (base / conventions).read_text()
    merged = conventions + "\n\n---\n\n" + tpl
    return merged.format_map(_SafeDict(
        {"lang_name": LANG_NAMES.get(lang, lang), **ctx}))
```

## Key design decisions

- **Conventions are always prefixed, never optional.** Every prompt an agent sees starts with the same authoring rules (output language, `&lt;details&gt;` source block, mandatory Mermaid flow diagrams, relative cross-page links, no fabrication), so page-writing, planning, update, and triage tasks cannot drift apart in format. Translation is the one exception, swapping in `conventions_translate.md` because its rules differ.
- **Templates are plain Markdown with `{placeholder}` substitution**, not a templating engine. The only processing is `format_map` over a `_SafeDict`; there are no conditionals or loops, which keeps templates readable as standalone documents and makes a missing context value a visible `{placeholder}` in the prompt rather than a crash.
- **Language is a directory, not a string table.** Each output language has a full parallel set of templates under `prompts/<lang>/`, so wording can be idiomatic per language; the cost is that adding a language means translating every file and adding one `LANG_NAMES` entry.
- **Prompts are rendered at packet-issue time and frozen into the packet file.** Once `tasks.issue` writes `<id>.prompt.md`, later template edits do not affect the outstanding task; the agent works from exactly the text on disk. See [7 Page Generation](7-Page-Generation.md) for how packets are consumed and validated, and [11 Verification and Mermaid](11-Verification-and-Mermaid.md) for the checks that enforce the conventions mechanically.

Sources:
- `dwwm/planner.py`
- `prompts/en/conventions.md`

<sub>Generated by deepwiki-with-muse from `deepwiki-self` @ `79c847f06`</sub>
