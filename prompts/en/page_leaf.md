# Task: write wiki page {page_id} — "{page_title}"

Repository: `{repo}`
Write exactly this file: `{page_abs}`

## What this page covers

Source files:

{sources}

Child pages (link to them where relevant — paths are already relative to
this page's directory):

{children}

Sibling pages (same section — relative links):

{siblings}

Top-level sections (for context links — relative paths too; never replace
them with URLs):

{sections}

## Page structure

1. `# {page_title}` first line, then the `<details>` source block (see
   conventions).
2. One-paragraph purpose — what this part of the system concretely does.
3. `## Responsibilities` — bullet list of real duties.
4. `## Processing flow` — **a Mermaid `sequenceDiagram` or `flowchart`**
   tracing the actual execution path through the named functions/files.
   This is the most important section: a reader must be able to see *how the
   code runs*, not just what exists.
5. `## Key files` — table `file | role` citing `path:Symbol`.
6. `## Public API / entry points` — signatures other code calls (omit if none).
7. `## Key data structures` — the central structs/classes/records this
   component is built around. For EACH one: quote the definition verbatim
   in a fenced code block, cite `path:Symbol`, and explain every important
   field plus the invariants connecting them. Mandatory whenever such
   types exist in the page's sources — if none do, omit the section.
8. `## Internal structure` — state, notable patterns and gotchas (a second
   diagram here is welcome when it clarifies flow).
9. `## Edge cases and invariants` — concurrency rules, error/failure paths,
   limits, important constants and why they are what they are (omit only if
   genuinely nothing exists).
10. `Sources:` — repo-relative list at the end.

Keep it dense and specific: name real functions, structs, constants, config
knobs. Cover the mechanics a reader cannot guess — how the code behaves
under contention, on malformed input, at boundaries. 120–400 lines is a
good target; use more when the component is genuinely complex.
