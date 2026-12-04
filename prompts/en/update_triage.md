# Task: triage an incremental wiki update for `{repo}`

The repository at `{repo}` (a pinned snapshot at the target commit) has
an existing generated wiki under `{out}`. Files changed since the wiki was
last generated. Decide which wiki pages must be refreshed or created — and
nothing more: every page you name costs a full regeneration.

You may inspect the repository (diff-relevant code, callers) and read the
existing wiki pages under `{out}` to judge relevance. Do NOT edit any
file.

## Changed files

{changed}

## Added files

{added}

## Deleted files

{deleted}

## Pages already selected (their recorded sources include a changed file)

These will be refreshed anyway — do not repeat them in `related`.

{selected}

## Candidate pages (they import changed code — reverse dependencies)

Include one in `related` only if the change actually alters what that page
describes (e.g. a signature, behaviour or data structure it documents).

{candidates}

## New code not covered by any page

{uncovered}

## Existing page catalog

`id | title | file | kind | parent | sources`

{catalog}

## Output contract — RETURN THE JSON AS YOUR ANSWER

Return a single JSON object as your answer to this task (the packet's
result). Do not write any file.

Schema (every key optional; use empty lists when nothing applies):

```json
{{
  "related": [{{"id": "4.2", "reason": "documents Parse(), whose signature changed"}}],
  "assign": [{{"file": "internal/parser/lexer_util.go", "page": "4.1"}}],
  "new_pages": [{{"parent": "4", "title": "Error Recovery", "slug": "error-recovery",
                  "kind": "leaf", "sources": ["internal/parser/recover.go"]}}],
  "remove": [{{"id": "7.3", "reason": "the whole subsystem was deleted"}}]
}}
```

- `related`: existing pages (ids from the catalog) NOT already selected
  whose content is made stale by the change. Give a concrete reason.
- `assign`: new/uncovered files that an existing page should cover (that
  page gets refreshed and the file added to its sources). Prefer this over
  a new page when the file extends an existing component.
- `new_pages`: only for genuinely new subsystems/components no page covers.
  `parent` is an existing page id or `null` for a new top-level page
  (depth ≤3 overall, so the parent id has at most one dot). `kind` is
  `leaf` or `section`. `sources` are repo-relative paths of existing files.
  `slug` is optional: an ASCII kebab-case English slug used for the page's
  file name (e.g. `error-recovery`); when omitted it is derived from the
  title. Do not give ids or full file names — they are assigned
  automatically.
- `remove`: pages whose entire subject was deleted from the repository.
- Documentation, config and test-data changes rarely warrant anything
  beyond the already-selected pages. When in doubt, leave it out.

Return JSON only — no commentary before or after it.
