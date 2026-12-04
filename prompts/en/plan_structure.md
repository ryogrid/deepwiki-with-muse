# Task: plan the wiki structure for `{repo}`

You are planning a DeepWiki-style documentation wiki for the repository at
`{repo}`. Explore it (tree, manifests, README, key entry points) and produce a
page tree. The wiki is written in English, so page `title`s are English.

## Repository digest

{digest}

## Existing wiki structure

{existing_structure}

If pages are listed above, this is a re-plan of an existing wiki whose
pages are already generated — every renumbered or renamed page costs a full
regeneration. So:

- Keep each existing page's `id`, `title` and `file` exactly as listed
  whenever the page is still appropriate. One exception: if an existing
  `title` is not in English (the wiki's language is being switched),
  translate the title into English — and still keep its `id` and `file`
  unchanged.
- Add new pages by appending new ids after the existing siblings (e.g. a
  new top-level section after the last top-level id, a new child after the
  last child) — even if that places them after the Glossary. Never
  renumber existing pages to make room.
- Drop a page only when its subject no longer exists in the repository.

## Output contract — RETURN THE JSON AS YOUR ANSWER

Return a single JSON object as your answer to this task (the packet's
result). Do not write any file.

Schema:

```json
{{
  "pages": [
    {{
      "id": "2.3.1",
      "title": "Join Optimization",
      "file": "2-Core-Architecture/2.3-Planner/2.3.1-Join-Optimization.md",
      "parent": "2.3",
      "kind": "leaf",
      "sources": ["internal/planner/join.go"],
      "diagrams": ["sequence", "flowchart"]
    }}
  ]
}}
```

Rules for the tree:

- `id` is a dotted number (`2`, `2.3`, `2.3.1`); depth ≤3.
- `file` mirrors the id: `N-Slug.md` for top-level pages,
  `N-Slug/N.M-Sub.md` for children, nested dirs for depth 3. Slug is
  kebab-case of the title.
- `parent` is the id of the parent page, or null for top-level pages.
- `kind` is `section` (has children — an overview page), `leaf`, or `index`.
  Include exactly one page with `kind: "index"` — the project overview page
  (system diagram + module map). Its `file` must NOT be `README.md` — the
  top-level `README.md` is generated automatically as the topic index; use
  e.g. `1-Overview.md`.
- `sources` lists the repo-relative files that page should cover (10–30 files
  for a leaf, fewer for sections). Every non-trivial source file should end
  up covered by some page — check the digest for directories you have not
  assigned anywhere.
- `diagrams` declares which mermaid types the page should contain.
- Cover the whole codebase broadly AND deeply: aim for 40–120 pages total.
  Group by subsystem (e.g. "Parser", "Storage", "Networking"), not by
  directory mechanically — use the digest plus your own exploration to find
  the real architecture.
- Prefer deeper trees over wide shallow pages: when a subsystem has several
  distinct components, split it — a leaf page per component, grouped under
  a section page (use depth 3 where a subsystem is large, e.g.
  `5-Query-Planner/5.2-Joins/5.2.1-Nested-Loop.md`). One leaf should cover
  one cohesive component, not a grab-bag of unrelated files.
- Also plan cross-cutting pages when the codebase has them: error handling
  strategy, concurrency model, build/codegen, config system. Test code
  (Go `*_test.go`) is out of scope — do not plan pages about it.
- Include a final top-level "Glossary" leaf page.

Return JSON only — no commentary before or after it.
