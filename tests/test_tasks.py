"""The task-packet protocol (dwwm.tasks): issue/poll/consume, result
parsing, the `tasks` subcommand, and git URL resolution for --repo."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import fake_responder as fr
from dwwm import cli, db as dbm, gitutil, tasks


def _db(d):
    return dbm.open_db(Path(d) / "out")


class PacketTest(unittest.TestCase):
    def test_issue_poll_consume_cycle(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out"
            db = _db(d)
            pkt = tasks.issue(db, out, task_id="plan-a1",
                              kind=tasks.KIND_PLAN, prompt="PLAN PROMPT",
                              title="plan", attempt=1)
            self.assertEqual(pkt["id"], "plan-a1")
            self.assertEqual(pkt["kind"], "plan")
            tdir = tasks.tasks_dir(out)
            self.assertEqual((tdir / "plan-a1.prompt.md").read_text(),
                             "PLAN PROMPT")
            # The prompt is mirrored to logs/, as agent prompts always were.
            self.assertEqual(
                (out / ".dwwm" / "logs" / "plan-a1.prompt.md").read_text(),
                "PLAN PROMPT")
            meta = json.loads((tdir / "plan-a1.json").read_text())
            self.assertEqual(meta["expected"]["result_file"],
                             str(tdir / "plan-a1.result.json"))
            self.assertEqual([s["id"] for s in
                              tasks.pending_summaries(db, out)], ["plan-a1"])
            self.assertEqual(tasks.ready(db, out), [])
            # Fulfil it: result + done files.
            (tdir / "plan-a1.result.json").write_text(
                json.dumps({"pages": []}))
            (tdir / "plan-a1.done.json").write_text(
                json.dumps({"status": "ok"}))
            ready = tasks.ready(db, out)
            self.assertEqual([r["id"] for r in ready], ["plan-a1"])
            self.assertEqual(tasks.result_text(out, "plan-a1"),
                             json.dumps({"pages": []}))
            rec = tasks.consume(db, out, "plan-a1")
            self.assertEqual(rec["done_status"], "ok")
            self.assertEqual(tasks.pending_summaries(db, out), [])
            db.close()

    def test_error_done_is_a_failed_attempt(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out"
            db = _db(d)
            tasks.issue(db, out, task_id="page-1-a1",
                        kind=tasks.KIND_PAGE, prompt="P",
                        target_file=str(out / "1.md"), attempt=1)
            tdir = tasks.tasks_dir(out)
            (tdir / "page-1-a1.done.json").write_text(json.dumps(
                {"status": "error", "message": "usage limit"}))
            rec = tasks.ready(db, out)[0]
            self.assertEqual(rec["done_status"], "error")
            self.assertEqual(rec["error"], "usage limit")
            db.close()

    def test_result_text_shapes(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out"
            db = _db(d)
            tdir = tasks.tasks_dir(out)
            tdir.mkdir(parents=True, exist_ok=True)
            f = tdir / "x.result.json"
            self.assertIsNone(tasks.result_text(out, "x"))
            f.write_text(json.dumps({"text": "EDITED: done"}))
            self.assertEqual(tasks.result_text(out, "x"), "EDITED: done")
            f.write_text("not json at all")
            self.assertEqual(tasks.result_text(out, "x"), "not json at all")
            f.write_text(json.dumps({"a": 1}))
            self.assertEqual(json.loads(tasks.result_text(out, "x")),
                             {"a": 1})
            db.close()

    def test_clear_unconsumed(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out"
            db = _db(d)
            tasks.issue(db, out, task_id="plan-a1", kind=tasks.KIND_PLAN,
                        prompt="P", attempt=1)
            dbm.set_state(db, "plan_flow", "{}")
            self.assertEqual(tasks.clear_unconsumed(db, out), 1)
            self.assertEqual(tasks.pending_summaries(db, out), [])
            self.assertIsNone(dbm.get_state(db, "plan_flow"))
            self.assertFalse((tasks.tasks_dir(out) / "plan-a1.json")
                             .exists())
            db.close()


class TasksCommandTest(unittest.TestCase):
    def test_tasks_lists_pending_as_json(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out"
            db = dbm.open_db(out)
            tasks.issue(db, out, task_id="page-1-a1",
                        kind=tasks.KIND_PAGE, prompt="P",
                        target_file=str(out / "1.md"), attempt=2)
            db.close()
            import io
            from contextlib import redirect_stdout
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["tasks", "--out", str(out)])
            self.assertEqual(rc, 0)
            listed = json.loads(buf.getvalue())["tasks"]
            self.assertEqual([t["id"] for t in listed], ["page-1-a1"])
            self.assertEqual(listed[0]["attempt"], 2)
            self.assertEqual(listed[0]["expected"]["target_file"],
                             str(out / "1.md"))
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["tasks", "--out", str(out), "--clear-stale"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue()), {"cleared": 1})


class GitUrlTest(unittest.TestCase):
    def test_looks_like_url(self):
        for u in ("https://github.com/o/r", "https://github.com/o/r.git",
                  "git@github.com:o/r.git", "ssh://git@h/o/r",
                  "file:///tmp/r"):
            self.assertTrue(gitutil.looks_like_url(u), u)
        for p in ("/home/x/repo", "repo", "../repo", "./repo"):
            self.assertFalse(gitutil.looks_like_url(p), p)

    def test_url_repo_name(self):
        self.assertEqual(gitutil.url_repo_name(
            "https://github.com/owner/repo"), "repo")
        self.assertEqual(gitutil.url_repo_name(
            "https://github.com/owner/repo.git/"), "repo")
        self.assertEqual(gitutil.url_repo_name(
            "git@github.com:owner/repo.git"), "repo")

    def test_ensure_clone_and_refresh(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "src"
            src.mkdir()
            (src / "a.txt").write_text("one\n")
            for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "i"]):
                subprocess.run(["git", "-C", str(src), "-c",
                                "user.email=t@t", "-c", "user.name=t",
                                *args], capture_output=True)
            dest = Path(d) / "clone"
            self.assertIsNone(gitutil.ensure_clone(
                f"file://{src}", dest))
            self.assertEqual((dest / "a.txt").read_text(), "one\n")
            sha1 = gitutil.head_sha(dest)
            (src / "a.txt").write_text("two\n")
            subprocess.run(["git", "-C", str(src), "-c", "user.email=t@t",
                            "-c", "user.name=t", "commit", "-qam", "2"],
                           capture_output=True)
            self.assertIsNone(gitutil.ensure_clone(
                f"file://{src}", dest))
            self.assertNotEqual(gitutil.head_sha(dest), sha1)
            self.assertEqual((dest / "a.txt").read_text(), "two\n")

    def test_clone_failure_names_the_url(self):
        with tempfile.TemporaryDirectory() as d:
            url = f"file://{d}/no-such-repo"
            err = gitutil.ensure_clone(url, Path(d) / "clone")
            self.assertIsNotNone(err)
            self.assertIn(url, err)

    def test_cli_run_from_file_url(self):
        """End to end: --repo as a clone URL generates into OUT, with the
        wiki labelled by the URL's repo name, not 'src-clone'."""
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "myrepo"
            src.mkdir()
            (src / "go.mod").write_text("module example.com/t\n\ngo 1.22\n")
            (src / "main.go").write_text("package main\nfunc main() {}\n")
            for args in (["init", "-q"], ["add", "-A"],
                         ["commit", "-qm", "i"]):
                subprocess.run(["git", "-C", str(src), "-c",
                                "user.email=t@t", "-c", "user.name=t",
                                *args], capture_output=True)
            out = Path(d) / "out"
            rc = fr.drive_cli(["run", "--repo", f"file://{src}",
                               "--out", str(out)], out)
            self.assertEqual(rc, 0)
            self.assertTrue((out / ".dwwm" / "src-clone").is_dir())
            self.assertTrue((out / "1-Overview.md").is_file())
            self.assertIn("from `myrepo`",
                          (out / "1-Overview.md").read_text())


if __name__ == "__main__":
    unittest.main()
