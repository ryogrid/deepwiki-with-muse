# Task: write wiki page {page_id} — "{page_title}" (section overview)

Repository: `{repo}`
Write exactly this file: `{page_abs}`

This is a **section/overview** page: it orients the reader and links to its
child pages. Do not duplicate child-page detail.

## Child pages (paths are already relative to this page's directory)

{children}

## Top-level sections (for context links — relative paths, use them as-is,
never turn them into URLs)

{sections}

## Source files in scope

{sources}

## Page structure

1. `# {page_title}` first line, then the `<details>` source block.
2. 1–2 paragraphs: what this subsystem is, where data/control enters and
   leaves it.
3. `## Components` — one bullet per child page/component with a one-line
   description and relative link to the child page file.
4. `## Subsystem diagram` — **a Mermaid `flowchart TD`** showing the
   components and the data/control flow between them and neighboring
   subsystems. Every box must be a real package/file.
5. `## Data flow` — numbered walkthrough of the main path with `file:Symbol`
   citations; add a `sequenceDiagram` if the flow is request/response shaped.
6. `## Shared data types` — the structs/classes/records passed between the
   components (the subsystem's vocabulary). Quote definitions verbatim in
   fenced code blocks with `path:Symbol` cites and explain the important
   fields. Mandatory when such types exist — a reader needs their shape
   before the child pages make sense.
7. `## Key design decisions` — only load-bearing facts a newcomer needs.
8. `Sources:` — repo-relative list.

Target 80–250 lines.
