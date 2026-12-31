# Running deepwiki-with-muse via Muse

This tool is driven by **Muse** (the chat agent), not by a coding-agent
CLI. You ask Muse in chat to run it. The target is always a repository
hosted on GitHub, identified by its GitHub URL. Every request follows
the same two steps:

1. **Get the tool** — Muse clones this tool's own repository
   (https://github.com/ryogrid/deepwiki-with-muse) into its own
   workspace, or pulls the latest version if it already has a copy
   there.
2. **Run it** — Muse executes the deterministic driver (`dwwm`)
   against the target repository. Whenever the driver stops with task
   packets pending (exit code 3), Muse spawns one subagent per packet
   to do the actual reading/writing, then re-runs the driver until the
   wiki is finished.

You never specify or manage any clone locations or working
directories: Muse clones both this tool and the target repository
into its own workspace and works there.

**How the wiki reaches you:** Muse writes the generated pages to a
working copy of the target repository in its own workspace first, in
the `deepwiki/` directory. That local write is only a staging step
toward the push. The wiki is delivered by committing that `deepwiki/`
directory and pushing it to the target repository on GitHub; for a
Muse user, the pushed `deepwiki/` directory in the target repository
is the deliverable, and there is no other way to receive the wiki.

Copy one of the templates below into the chat and fill in the fields.

## Prerequisites (all templates)

- **GitHub access**: grant your Muse access to the repositories it
  needs — this tool's repository (so Muse can clone it) and the
  target repository on GitHub (GitHub App repository selection). For
  the target repository, Muse needs write (push) access: the
  finished wiki is committed and pushed into it.
- **Long-running**: generation proceeds via many subagents and can take
  a while for a large repository. Progress is reported as pages
  complete.
- **Output location**: by default the wiki goes to the `deepwiki`
  directory at the root of the target repository. Each template has a
  single **Output:** line carrying that default — it names a directory
  inside the target repository, and it is the only line you may need
  to edit: change it if you want the wiki somewhere else in the
  repository.
- **Optional requests**: each template also has an **Optional:** line.
  Leave it empty if you have nothing to add; anything you write there
  is passed to Muse as additional instructions for the run — for
  example, the plan will leave any folders you exclude out of the
  wiki. If you limit the wiki to specific folders or files, Muse passes
  them to the driver as `--include`, and later updates keep to them.
- **Delivery is by push**: Muse first writes the results (Markdown
  pages plus a `.dwwm/` state directory) into the `deepwiki` directory
  of its working copy of the target repository — that local write is
  only staging. When generation finishes, Muse commits that
  `deepwiki` directory and pushes it to the target repository on
  GitHub; the pushed copy is what you receive. The `.dwwm/` state
  directory includes the wiki state database, delivered inside the
  repository as `.dwwm/wiki.db.b64`: the driver automatically
  restores `wiki.db` from it when opening the wiki and re-encodes it
  when a run finishes, so the pushed copy carries the complete state
  for the next update.

## Generate a wiki

```
Please generate a wiki for the repository listed below using
deepwiki-with-muse.

Step 1 — Get the tool: clone
https://github.com/ryogrid/deepwiki-with-muse into your own workspace
(if you already have a copy there, pull the latest version instead)
and run the tool from there.
Step 2 — Run it against the target repository: clone the target
repository into your own workspace as well (I have granted your Muse
access to it) and generate the wiki there.

- Target repository: <https://github.com/OWNER/REPO>
- Output: deepwiki
- Language: <en|ja>
- Optional: <anything else you want Muse to take into account — for
  example folders to exclude, or limiting the wiki to specific
  folders; leave empty if none>
- Run the full pipeline (scan → plan → generate → verify) and keep
  driving the task-packet loop with subagents until it finishes.
- Report the final page count and any pages that failed.
- When the pipeline finishes, commit the generated wiki (in the
  directory named by the Output line) and push it to the target
  repository.
```

## Update an existing wiki

```
Please update the wiki for the repository listed below using
deepwiki-with-muse.

Step 1 — Get the tool: clone
https://github.com/ryogrid/deepwiki-with-muse into your own workspace
(if you already have a copy there, pull the latest version instead)
and run the tool from there.
Step 2 — Run it against the target repository: clone the target
repository into your own workspace as well (I have granted your Muse
access to it) and update the wiki there.

- Target repository: <https://github.com/OWNER/REPO>
- Output: deepwiki
- Optional: <anything else you want Muse to take into account — for
  example folders to exclude, or limiting the wiki to specific
  folders; leave empty if none>
- Run the incremental update (only pages affected by changes since the
  last generation are refreshed; new code gets new pages).
- Keep driving the task-packet loop with subagents until it finishes.
- Report which pages were patched, rewritten, added, or removed.
- When the update finishes, commit the updated wiki (in the directory
  named by the Output line) and push it to the target repository.
```

(The **Output:** line names the directory, inside the target
repository, that holds the existing wiki — `deepwiki` at the
repository root unless you changed it when generating; edit the line
to match.)

## Verify only

```
Please verify the wiki for the repository listed below with
deepwiki-with-muse.

Step 1 — Get the tool: clone
https://github.com/ryogrid/deepwiki-with-muse into your own workspace
(if you already have a copy there, pull the latest version instead)
and run the tool from there.
Step 2 — Run `dwwm verify` against the target repository: clone the
target repository into your own workspace (I have granted your Muse
access to it) and check the wiki there.

- Target repository: <https://github.com/OWNER/REPO>
- Output: deepwiki
- Optional: <anything else you want Muse to take into account — for
  example folders to exclude, or limiting the wiki to specific
  folders; leave empty if none>
- Report any problems you find. Do not regenerate anything.
```

## How Muse runs it (background)

1. Muse clones https://github.com/ryogrid/deepwiki-with-muse into
   its own workspace (or updates an existing copy there) and works
   from there. It likewise clones the target repository from GitHub
   into its own workspace. None of these locations are specified or
   managed by the user.
2. Muse runs the driver (`scripts/run_wiki.sh run`, or the matching
   `make` target) against its working copy of the target repository,
   with the wiki output directed at the `deepwiki` directory of that
   working copy unless the request's **Output:** line says otherwise.
3. The driver scans and pins the source tree, then stops with exit
   code 3 and a JSON list of pending task packets (stored in the
   working copy's `.dwwm/tasks/` directory).
4. Muse spawns one subagent per packet. Each subagent follows its
   prompt exactly: page packets write one Markdown file; plan/triage
   packets answer with JSON; every packet is completed with a
   `.done.json` marker.
5. Muse re-runs the driver, which validates the results, and repeats
   steps 3–4 until the driver exits 0 (or reports failures/aborts).
   The driver also has a `tasks` subcommand to list pending packets,
   or abandon them if a run needs a fresh start.
6. When the driver finishes, Muse commits the generated or updated
   `deepwiki` directory in its working copy of the target repository
   and pushes it to the target repository on GitHub. The files in the
   working copy are only the staging area for that push — the pushed
   `deepwiki` directory is the deliverable.
