# Task: refresh wiki page {page_id} — "{page_title}"

Repository: `{repo}`
Rewrite this file: `{page_abs}`

This page is being refreshed because it is related to a change in the
repository. The "Why this page is being refreshed" section appended at the
end of this prompt gives the reason (its recorded source files changed, the
update triage judged it related to the change, a new child page was added
under it, it links to a removed page, …), and "Files changed" names the
changed files that concern it (it may be empty when the reason alone
explains the refresh). Re-read the current code — changed files first, then
enough of the rest of the page's sources to keep the page coherent — and
rewrite the page. Address the stated reason explicitly (e.g. link a new
child page, drop links to removed pages).

The existing page at `{page_abs}` may be read as a starting point, but trust
the code, not the old prose — descriptions and diagrams must match what the
code does NOW. Write the refreshed page in English even if the existing page
is in another language (translate its title too).

All source files for this page (full coverage list, not just the changed
ones):

{sources}

Child pages (relative links — links between wiki pages must stay relative
paths from this page's directory, never URLs):

{children}

Follow the same page structure as a fresh page (see conventions: `<details>`
block, `## Key data structures` with verbatim type definitions, mandatory
mermaid flow/sequence diagram, `Sources:` list), with the same English
headings (`## Responsibilities`, `## Processing flow`, `## Key files`, …;
for a section page `## Components`, `## Subsystem diagram`, …). Remove references to
deleted files and any citation of test files (`*_test.go`); add newly-introduced important entry points. When a key
type's definition changed, re-quote the current code — never keep a stale
definition.
