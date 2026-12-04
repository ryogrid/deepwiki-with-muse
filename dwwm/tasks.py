"""Task packets: the ONLY seam between the dwwm driver and the agent.

The driver never invokes an agent itself. When a caller (planner,
generator, updater triage) needs agent work, it renders the prompt exactly
as before, writes a *task packet* under ``<OUT>/.dwwm/tasks/`` and stops:
the command exits with code 3 (``EXIT_PENDING``) after printing a JSON
summary of the pending packets. An orchestrator — Muse, driving one
subagent per packet — fulfils the packets and re-runs the command, which
consumes the results and either finishes (exit 0) or stops again with a
fresh batch of packets.

Packet files for task ``<id>`` (all under ``<OUT>/.dwwm/tasks/``):

  ``<id>.json``       packet metadata written by the driver: id, kind,
                      title, prompt_file, expected artefacts, attempt.
  ``<id>.prompt.md``  the rendered prompt (also mirrored to
                      ``.dwwm/logs/<id>.prompt.md``, as prompts always
                      were).
  ``<id>.result.json``  written by the subagent for text-returning kinds
                      (plan, triage): the final answer — the JSON object
                      itself, or ``{"text": "..."}``. Patch tasks also use
                      it for their one-line verdict (EDITED / NO_CHANGE).
  ``<id>.done.json``  written by the subagent last:
                      ``{"status": "ok"}`` or
                      ``{"status": "error", "message": "..."}``.
  ``<id>.orig``       driver-side backup of a page file it rewrote before
                      issuing an update/translate packet (footer stripped);
                      restored verbatim when the attempt fails.

For file-writing kinds (page, translate, patch) the subagent writes or
edits the target file named in the packet metadata, exactly as the prompt
instructs; the driver validates it on the next run with the same
validation as always. A ``{"status": "error"}`` done file counts as a
failed attempt, with its message as the feedback — the same role a
non-zero agent exit code played before.

Packet rows live in the ``tasks`` table of wiki.db (statuses: pending →
ready → consumed). Attempts are counted when a packet is ISSUED, which is
what the pages.attempts bookkeeping always meant by an attempt.
"""

import json
import time
from pathlib import Path

EXIT_PENDING = 3

# Task kinds. plan/triage return their answer as text (result file);
# page/translate/patch write or edit a target file.
KIND_PLAN = "plan"
KIND_TRIAGE = "triage"
KIND_PAGE = "page"
KIND_TRANSLATE = "translate"
KIND_PATCH = "patch"
RESULT_KINDS = (KIND_PLAN, KIND_TRIAGE)
FILE_KINDS = (KIND_PAGE, KIND_TRANSLATE, KIND_PATCH)


class TasksPending(Exception):
    """The command must stop: packets are waiting for the orchestrator.
    Carries the packet summaries for the exit-3 JSON printout."""

    def __init__(self, packets: list[dict]):
        self.packets = packets
        super().__init__(f"{len(packets)} task packet(s) pending")


def tasks_dir(out_dir: str | Path) -> Path:
    return Path(out_dir) / ".dwwm" / "tasks"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def issue(db, out_dir: str | Path, *, task_id: str, kind: str, prompt: str,
          title: str = "", target_file: str | None = None,
          attempt: int = 1, context: dict | None = None) -> dict:
    """Write a packet for one agent task and record it pending.

    Returns the packet summary (see summary()). Any previous packet files
    for the same task id are replaced — task ids are unique per attempt,
    so a collision means a stale packet from an abandoned flow."""
    out_dir = Path(out_dir)
    tdir = tasks_dir(out_dir)
    tdir.mkdir(parents=True, exist_ok=True)
    prompt_file = tdir / f"{task_id}.prompt.md"
    prompt_file.write_text(prompt)
    # Prompts have always also lived under logs/ (diagnostics, tests).
    log_dir = out_dir / ".dwwm" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / f"{task_id}.prompt.md").write_text(prompt)
    for suffix in (".result.json", ".done.json"):
        (tdir / f"{task_id}{suffix}").unlink(missing_ok=True)

    expected: dict = {}
    if kind in RESULT_KINDS:
        expected["result_file"] = str(tdir / f"{task_id}.result.json")
    if target_file:
        expected["target_file"] = target_file
    if kind == KIND_PATCH:
        # A patch's verdict line (EDITED / NO_CHANGE) rides the result file.
        expected["result_file"] = str(tdir / f"{task_id}.result.json")
    meta = {
        "id": task_id, "kind": kind, "title": title,
        "prompt_file": str(prompt_file), "expected": expected,
        "attempt": attempt, "issued_at": _now(),
    }
    (tdir / f"{task_id}.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False))
    db.execute(
        "INSERT OR REPLACE INTO tasks(id, kind, title, status, attempt, "
        "context, created_at) VALUES(?,?,?,'pending',?,?,?)",
        (task_id, kind, title, attempt,
         json.dumps(context or {}, ensure_ascii=False), _now()))
    db.commit()
    return summary(db, out_dir, task_id)


def summary(db, out_dir: str | Path, task_id: str) -> dict:
    """The orchestrator-facing description of one packet."""
    row = db.execute(
        "SELECT id, kind, title, attempt FROM tasks WHERE id=?",
        (task_id,)).fetchone()
    tdir = tasks_dir(out_dir)
    meta = {}
    meta_path = tdir / f"{task_id}.json"
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text())
        except (OSError, json.JSONDecodeError):
            meta = {}
    return {
        "id": row[0], "kind": row[1], "title": row[2],
        "prompt_file": meta.get("prompt_file",
                                str(tdir / f"{task_id}.prompt.md")),
        "expected": meta.get("expected", {}),
        "attempt": row[3],
    }


def poll(db, out_dir: str | Path) -> None:
    """Mark pending packets whose done file has appeared as 'ready',
    recording the done status/error on the row."""
    tdir = tasks_dir(out_dir)
    rows = db.execute(
        "SELECT id FROM tasks WHERE status='pending'").fetchall()
    for (task_id,) in rows:
        done = tdir / f"{task_id}.done.json"
        if not done.is_file():
            continue
        status, error = "ok", None
        try:
            obj = json.loads(done.read_text())
            if isinstance(obj, dict) and obj.get("status") == "error":
                status, error = "error", str(obj.get("message") or "")
        except (OSError, json.JSONDecodeError) as e:
            status, error = "error", f"unreadable done file: {e}"
        db.execute(
            "UPDATE tasks SET status='ready', done_status=?, error=? "
            "WHERE id=?", (status, error, task_id))
    db.commit()


def _rows(db, kinds, status) -> list[dict]:
    q = "SELECT id, kind, title, attempt, context, done_status, error " \
        "FROM tasks WHERE status=?"
    args: list = [status]
    if kinds:
        q += " AND kind IN (%s)" % ",".join("?" * len(kinds))
        args += list(kinds)
    q += " ORDER BY rowid"
    out = []
    for r in db.execute(q, args):
        try:
            ctx = json.loads(r[4] or "{}")
        except json.JSONDecodeError:
            ctx = {}
        out.append({"id": r[0], "kind": r[1], "title": r[2],
                    "attempt": r[3], "context": ctx,
                    "done_status": r[5], "error": r[6]})
    return out


def ready(db, out_dir: str | Path, kinds=None) -> list[dict]:
    """Packets the orchestrator has completed and the driver has not yet
    consumed (oldest first). Polls the tasks dir first."""
    poll(db, out_dir)
    return _rows(db, kinds, "ready")


def live(db, out_dir: str | Path, kinds=None) -> list[dict]:
    """Packets issued and still awaiting the orchestrator."""
    poll(db, out_dir)
    return _rows(db, kinds, "pending")


def pending_summaries(db, out_dir: str | Path) -> list[dict]:
    """Summaries of every unconsumed packet (pending or ready) — what an
    exit-3 printout and `dwwm tasks` report."""
    poll(db, out_dir)
    rows = db.execute(
        "SELECT id FROM tasks WHERE status IN ('pending','ready') "
        "ORDER BY rowid").fetchall()
    return [summary(db, out_dir, r[0]) for r in rows]


def result_text(out_dir: str | Path, task_id: str) -> str | None:
    """The subagent's answer text for a packet, or None when no result
    file exists. Accepts the result file as: a JSON object with a "text"
    string (used verbatim), any other JSON value (re-serialized), or raw
    text (used as-is)."""
    f = tasks_dir(out_dir) / f"{task_id}.result.json"
    if not f.is_file():
        return None
    raw = f.read_text(errors="replace")
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    if isinstance(obj, dict) and isinstance(obj.get("text"), str):
        return obj["text"]
    if isinstance(obj, str):
        return obj
    return json.dumps(obj, ensure_ascii=False)


def write_log(out_dir: str | Path, task_id: str, ok: bool,
              detail: str = "") -> Path:
    """A per-task outcome log under .dwwm/logs/, as agent runs always
    produced: <task_id>.log with a header and the outcome."""
    log_dir = Path(out_dir) / ".dwwm" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{task_id}.log"
    log_path.write_text(
        f"# task: {task_id}\n# transport: task packet\n"
        f"# rc: {0 if ok else -1}\n\n{detail}\n")
    return log_path


def consume(db, out_dir: str | Path, task_id: str) -> dict:
    """Mark a ready packet consumed and return its row (with the done
    status/error). The caller interprets the produced artefact."""
    row = _rows(db, None, "ready")
    rec = next((r for r in row if r["id"] == task_id), None)
    if rec is None:
        # Already consumed or never ready — return whatever is recorded.
        r = db.execute(
            "SELECT id, kind, title, attempt, context, done_status, error "
            "FROM tasks WHERE id=?", (task_id,)).fetchone()
        rec = {"id": r[0], "kind": r[1], "title": r[2], "attempt": r[3],
               "context": json.loads(r[4] or "{}"),
               "done_status": r[5], "error": r[6]}
    db.execute("UPDATE tasks SET status='consumed' WHERE id=?", (task_id,))
    db.commit()
    return rec


def backup_path(out_dir: str | Path, task_id: str) -> Path:
    """Where the driver keeps the pre-issue original of a page file it
    rewrote (footer stripped) for an update/translate packet."""
    return tasks_dir(out_dir) / f"{task_id}.orig"


def clear_unconsumed(db, out_dir: str | Path) -> int:
    """Abandon every unconsumed packet (`dwwm tasks --clear-stale`):
    delete its files and rows, and drop the flow-state rows that refer to
    outstanding packets, so the next command starts those tasks fresh.
    Returns the number of packets cleared."""
    tdir = tasks_dir(out_dir)
    rows = db.execute(
        "SELECT id FROM tasks WHERE status IN ('pending','ready')"
    ).fetchall()
    for (task_id,) in rows:
        for suffix in (".json", ".prompt.md", ".result.json", ".done.json",
                       ".orig"):
            (tdir / f"{task_id}{suffix}").unlink(missing_ok=True)
    db.execute("DELETE FROM tasks WHERE status IN ('pending','ready')")
    for key in ("plan_flow", "triage_flow", "gen_flow", "run_flow",
                "update_flow"):
        db.execute("DELETE FROM state WHERE key=?", (key,))
    db.commit()
    return len(rows)
