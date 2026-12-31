## Source scope — this rule overrides everything above

The owner limited this wiki to the following paths of the repository. The
files at or under them are the ONLY repository files you may read, quote,
cite, link to or draw facts from:

{scope}

Existing wiki pages this task tells you to read or edit are not source files
and stay available. Beyond that:

- The snapshot on disk also holds files outside these paths. Everything there
  is off limits, including README files, manifests, docs and design notes: do
  not open them, do not look at them through git history, and do not look for
  a copy elsewhere. Give the paths above to every text search, e.g.
  `grep -rn PATTERN <path> ...`. A `git diff` command given in this task is
  limited to them already.
- When an in-scope file points to something outside (an import, a comment
  such as "see docs/foo.md"), do not follow it and do not describe what it
  supposedly contains. State only what the in-scope code shows; where an
  explanation lies outside, say what the code does and leave the reason out.
- When you list source files in a JSON answer, list files in scope only. When
  you plan the page tree, "the codebase" means these paths: plan no page about
  anything else, and drop an existing page whose whole subject lies outside.
