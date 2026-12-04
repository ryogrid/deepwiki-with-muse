"""Packet responder for tests: fulfils dwwm task packets with scripted
answers derived from the packet's prompt, mirroring what the old stub
agent CLI (fake_agent.py) produced, and drives the CLI / pipeline
functions through the exit-3 loop until they finish.

Behaviour knobs (environment variables, named after the old stub's):

  DWWM_FAKE_PAGE_FAIL=1   every page/translate/patch packet completes
                          with an error (e.g. usage limit) — trips the
                          circuit breaker / marks update pages failed.
  DWWM_FAKE_FLAKY=1       a page packet whose prompt carries no
                          retry-feedback marker writes an invalid page.
  DWWM_FAKE_REWRITE_FAIL=1  every "Rewrite this file" page packet writes
                          an invalid page.
  DWWM_FAKE_H1=<text>     page packets write "<text> <page id>" as H1.
  DWWM_FAKE_PATCH=<mode>  patch packets: default local edit; noop;
                          break (drop <details>); footer (append an old
                          footer stamp); drop-src (remove one <details>
                          entry); crash (edit, then report an error).
  DWWM_FAKE_TRIAGE=<json> triage answer: a JSON string, "invalid"
                          (garbage), or "fail" (error completion).
  DWWM_FAKE_TR_FAIL=1     translation packets write an invalid page.
  DWWM_FAKE_TR_FOOTER=dup translation packets append bogus footers.
  DWWM_FAKE_PLAN_JSON=<json>  plan answer (default: the fixed 3-page
                          structure the stub agent used to write).
  DWWM_FAKE_PLAN_FAIL=1   plan packets complete with an error.
  DWWM_FAKE_PLAN_INVALID=1  plan packets answer invalid JSON.
  DWWM_FAKE_SEEN=<dir>    record each page/patch target file as the
                          responder saw it, as <dir>/<pid>-<n>.md
                          ("-missing" suffix when there was no file).
"""

import json
import os
import re
from pathlib import Path

from dwwm import db as dbm, tasks


def minimal_page(title):
    body = "\n".join(f"Line {i} of documentation prose." for i in range(30))
    return (
        f"# {title}\n\n"
        "<details>\n<summary>Relevant source files</summary>\n\n"
        "- [`main.go`](main.go)\n\n</details>\n\n"
        f"{body}\n\n"
        "```mermaid\nflowchart TD\n    A[\"Entry\"] --> B[\"Work\"]\n```\n\n"
        "Sources:\n- main.go\n"
    )


DEFAULT_PLAN = {"pages": [
    {"id": "1", "title": "Overview", "file": "1-Overview.md",
     "parent": None, "kind": "index", "sources": ["main.go"],
     "diagrams": ["flowchart"]},
    {"id": "2", "title": "Core", "file": "2-Core.md",
     "parent": None, "kind": "section", "sources": ["main.go"],
     "diagrams": ["flowchart"]},
    {"id": "2.1", "title": "Main", "file": "2-Core/2.1-Main.md",
     "parent": "2", "kind": "leaf",
     "sources": ["main.go", "util.go"], "diagrams": ["sequence"]},
]}


def _record_seen(prompt, target):
    d = os.environ.get("DWWM_FAKE_SEEN")
    if not d:
        return
    d = Path(d)
    d.mkdir(parents=True, exist_ok=True)
    im = re.search(r"# Task: [^\n]*?page (\S+) — ", prompt)
    pid = im.group(1) if im else "x"
    n = len(list(d.glob(f"{pid}-*.md"))) + 1
    if target.is_file():
        (d / f"{pid}-{n}.md").write_text(target.read_text())
    else:
        (d / f"{pid}-{n}-missing.md").write_text("")


def _done(out_dir, task_id, status="ok", message=None, result=None):
    tdir = tasks.tasks_dir(out_dir)
    if result is not None:
        (tdir / f"{task_id}.result.json").write_text(
            result if isinstance(result, str)
            else json.dumps(result, ensure_ascii=False))
    done = {"status": status}
    if message:
        done["message"] = message
    (tdir / f"{task_id}.done.json").write_text(json.dumps(done))


def _patch(out_dir, task, prompt, target):
    _record_seen(prompt, target)
    task_id = task["id"]
    if os.environ.get("DWWM_FAKE_PAGE_FAIL"):
        _done(out_dir, task_id, "error", "usage limit reached")
        return
    mode = os.environ.get("DWWM_FAKE_PATCH", "")
    if mode == "noop":
        _done(out_dir, task_id, result={
            "text": "NO_CHANGE: the page is still accurate"})
        return
    text = target.read_text()
    lines = text.split("\n")
    if mode == "break":
        text = re.sub(r"<details>.*?</details>\n*", "", text,
                      flags=re.DOTALL)
    elif mode == "drop-src":
        i = text.index("</details>")
        head, tail = text[:i], text[i:]
        entries = re.findall(r"^- \[[^\n]*\n", head, flags=re.M)
        text = head.replace(entries[-1], "", 1) + tail
    else:
        start = next(i for i, l in enumerate(lines) if "</details>" in l)
        j = next(i for i in range(start + 1, len(lines))
                 if lines[i].strip() and not lines[i].startswith(
                     ("#", "`", "<", "-", "Sources")))
        lines[j] = "Patched prose line describing the new behaviour."
        text = "\n".join(lines)
        if mode == "footer":
            text = text.rstrip("\n") + (
                "\n\n<sub>Generated by deepwiki-with-muse from `x` @ "
                "`deadbeef1`</sub>\n")
    target.write_text(text)
    if mode == "crash":
        _done(out_dir, task_id, "error", "simulated crash after edit")
    else:
        _done(out_dir, task_id, result={
            "text": f"EDITED: patched {target.name}"})


def _page(out_dir, task, prompt, target):
    _record_seen(prompt, target)
    task_id = task["id"]
    if os.environ.get("DWWM_FAKE_PAGE_FAIL"):
        _done(out_dir, task_id, "error", "usage limit reached")
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    tm = re.search(r'page \S+ — "([^"]+)"', prompt) or \
        re.search(r"# Task:[^\n]*", prompt)
    title = tm.group(1) if tm and tm.lastindex else "Page"
    im = re.search(r"page (\S+) — \"", prompt)
    if os.environ.get("DWWM_FAKE_H1") and im:
        title = f"{os.environ['DWWM_FAKE_H1']} {im.group(1)}"
    if (os.environ.get("DWWM_FAKE_FLAKY") and
            "Previous attempt failed validation" not in prompt) or \
            (os.environ.get("DWWM_FAKE_REWRITE_FAIL") and
             "Rewrite this file:" in prompt):
        target.write_text("# %s\n\nincomplete — no details block\n" % title)
    else:
        target.write_text(minimal_page(title))
    _done(out_dir, task_id)


def _translate(out_dir, task, prompt, target):
    task_id = task["id"]
    if os.environ.get("DWWM_FAKE_PAGE_FAIL"):
        _done(out_dir, task_id, "error", "usage limit reached")
        return
    lm = re.search(r"translate wiki page \S+ into (\S+)", prompt)
    tm = re.search(r'(?:Suggested\s+title|推奨タイトル):\s*"([^"]+)"',
                   prompt)
    title = tm.group(1) if tm else "Page"
    title = (f"{title}（日本語）" if lm and lm.group(1) == "日本語"
             else f"{title} (translated)")
    if os.environ.get("DWWM_FAKE_TR_FAIL"):
        target.write_text(f"# {title}\n\nhalf translated\n")
        _done(out_dir, task_id)
        return
    text = minimal_page(title)
    if os.environ.get("DWWM_FAKE_TR_FOOTER") == "dup":
        text += ("\n<sub>Generated by deepwiki-with-muse from `x` @ `y`"
                 "</sub>\n") * 2
    target.write_text(text)
    _done(out_dir, task_id)


def fulfil(out_dir, task) -> None:
    """Fulfil one pending packet (a row dict from dwwm.tasks)."""
    out_dir = Path(out_dir)
    prompt = Path(task["prompt_file"]).read_text() \
        if task.get("prompt_file") else ""
    # Packet metadata from the .json file (target file lives there).
    meta_path = tasks.tasks_dir(out_dir) / f"{task['id']}.json"
    meta = json.loads(meta_path.read_text()) if meta_path.is_file() else {}
    if not prompt:
        pf = meta.get("prompt_file")
        prompt = Path(pf).read_text() if pf else ""
    kind = task["kind"]
    if kind == tasks.KIND_PLAN:
        if os.environ.get("DWWM_FAKE_PLAN_FAIL"):
            _done(out_dir, task["id"], "error", "usage limit reached")
        elif os.environ.get("DWWM_FAKE_PLAN_INVALID"):
            _done(out_dir, task["id"], result="not json at all")
        else:
            spec = os.environ.get("DWWM_FAKE_PLAN_JSON")
            _done(out_dir, task["id"],
                  result=json.loads(spec) if spec else DEFAULT_PLAN)
        return
    if kind == tasks.KIND_TRIAGE:
        spec = os.environ.get("DWWM_FAKE_TRIAGE", "")
        if spec == "fail":
            _done(out_dir, task["id"], "error", "usage limit")
        elif spec == "invalid":
            _done(out_dir, task["id"], result="not json at all")
        else:
            _done(out_dir, task["id"], result=json.loads(spec) if spec
                  else {"related": [], "assign": [], "new_pages": [],
                        "remove": []})
        return
    target = Path(meta.get("expected", {}).get("target_file", ""))
    if kind == tasks.KIND_PATCH:
        _patch(out_dir, task, prompt, target)
    elif kind == tasks.KIND_TRANSLATE:
        _translate(out_dir, task, prompt, target)
    else:
        _page(out_dir, task, prompt, target)


def fulfil_pending(out_dir) -> int:
    """Fulfil every packet currently pending under `out_dir`. Returns
    how many were fulfilled."""
    out_dir = Path(out_dir)
    db = dbm.open_db(out_dir)
    try:
        pending = tasks.live(db, out_dir)
        summaries = {s["id"]: s for s in
                     tasks.pending_summaries(db, out_dir)}
        for rec in pending:
            fulfil(out_dir, {**rec, **summaries.get(rec["id"], {})})
        return len(pending)
    finally:
        db.close()


def drive_call(fn, out_dir, *args, **kwargs):
    """Call fn(*args, **kwargs); whenever it stops with TasksPending,
    fulfil all pending packets and call it again. Returns fn's result
    (other exceptions propagate)."""
    while True:
        try:
            return fn(*args, **kwargs)
        except tasks.TasksPending:
            if not fulfil_pending(out_dir):
                raise


def drive_cli(argv, out_dir) -> int:
    """Run cli.main(argv) until it returns something other than exit
    code 3, fulfilling pending packets between invocations. Returns the
    final exit code."""
    from dwwm import cli
    while True:
        rc = cli.main(argv)
        if rc != tasks.EXIT_PENDING:
            return rc
        if not fulfil_pending(out_dir):
            raise RuntimeError("exit 3 with no pending packets")
