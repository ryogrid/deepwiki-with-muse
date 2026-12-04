import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fake_responder as fr
from dwwm import db as dbm, indexer, planner, updater


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c",
         "user.name=t", *args], capture_output=True, text=True)


def page_text(title, body_extra=""):
    body = "\n".join(f"prose line {i}" for i in range(30))
    return (f"# {title}\n\n<details>\n<summary>Relevant source files</summary>"
            f"\n\n- [`main.go`](main.go)\n\n</details>\n\n{body}\n\n"
            f"{body_extra}\n\n```mermaid\nflowchart TD\n    A --> B\n```\n\n"
            "Sources:\n- main.go\n")


STRUCTURE = {"pages": [
    {"id": "1", "title": "Idx", "file": "1-Idx.md", "parent": None,
     "kind": "index", "sources": []},
    {"id": "2", "title": "Core", "file": "2-Core.md", "parent": None,
     "kind": "section", "sources": ["main.go"]},
    {"id": "2.1", "title": "PkgB", "file": "2-Core/2.1-PkgB.md",
     "parent": "2", "kind": "leaf", "sources": ["pkg/b/b.go"]},
    {"id": "3", "title": "Docs", "file": "3-Docs.md", "parent": None,
     "kind": "leaf", "sources": ["README.md"]},
]}


class UpdateTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.repo = Path(self.dir.name) / "repo"
        self.repo.mkdir()
        (self.repo / "go.mod").write_text("module example.com/x\n\ngo 1.22\n")
        (self.repo / "main.go").write_text(
            'package main\nimport "example.com/x/pkg/b"\n'
            'func main() { b.Hi() }\n')
        (self.repo / "README.md").write_text("# x\n")
        pkg = self.repo / "pkg" / "b"
        pkg.mkdir(parents=True)
        (pkg / "b.go").write_text("package b\nfunc Hi() {}\n")
        tmp = self.repo / "tmp"
        tmp.mkdir()
        (tmp / "scratch.go").write_text("package tmp\n")
        git(self.repo, "init", "-q")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")
        self.out = Path(self.dir.name) / "out"
        self.db = dbm.open_db(self.out)
        dbm.set_state(self.db, "repo_root", str(self.repo))
        indexer.scan(self.repo, self.db, out_dir=self.out, excludes={"tmp"})
        planner.apply_structure(self.db, STRUCTURE)
        for p in STRUCTURE["pages"]:
            f = self.out / p["file"]
            f.parent.mkdir(parents=True, exist_ok=True)
            extra = ("See [PkgB](2-Core/2.1-PkgB.md)." if p["id"] == "2"
                     else "")
            f.write_text(page_text(p["title"], extra))
        self.db.execute("UPDATE pages SET status='done'")
        self.db.commit()
        (self.out / ".dwwm" / "structure.json").write_text(
            json.dumps(STRUCTURE))
        dbm.set_state(self.db, "last_generated_sha", self._head())

    def tearDown(self):
        self.db.close()
        self.dir.cleanup()

    def _head(self):
        return git(self.repo, "rev-parse", "HEAD").stdout.strip()

    def _commit(self, msg="c"):
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", msg)

    def _update(self, triage=None, **env):
        e = {}
        if triage is not None:
            e["DWWM_FAKE_TRIAGE"] = (triage if isinstance(triage, str)
                                     else json.dumps(triage))
        e.update(env)
        with mock.patch.dict(os.environ, e):
            return fr.drive_call(updater.update, self.out,
                                 self.repo, self.out, self.db)

    def _logs(self, prefix):
        return sorted(p.name for p in (self.out / ".dwwm" / "logs").glob(
            f"{prefix}*.log"))

    def _ids(self):
        return {r[0] for r in self.db.execute("SELECT id FROM pages")}

    def test_noop(self):
        res = self._update()
        self.assertEqual(res, {"mode": "noop"})
        self.assertEqual(self._logs(""), [])

    def test_go_test_files_ignored(self):
        """*_test.go is never a change, never a page source — including a
        wiki indexed before the rule existed (no mass regeneration)."""
        # Simulate a pre-rule index: a test file row + coverage of page 2.1.
        self.db.execute("INSERT INTO files(path,lang,sha256,bytes,lines) "
                        "VALUES('pkg/b/b_test.go','go','x',1,1)")
        self.db.execute("INSERT INTO page_sources(page_id,src) "
                        "VALUES('2.1','pkg/b/b_test.go')")
        self.db.commit()
        (self.repo / "pkg" / "b" / "b_test.go").write_text("package b\n")
        (self.repo / "pkg" / "c_test.go").write_text("package pkg\n")
        self._commit()
        res = self._update()
        self.assertEqual(res["mode"], "noop")
        self.assertEqual(self._logs(""), [])
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM files WHERE path LIKE '%_test.go'").fetchone())
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM page_sources WHERE src LIKE '%_test.go'"
        ).fetchone())

    def test_excluded_dir_change_is_noop(self):
        (self.repo / "tmp" / "scratch.go").write_text("package tmp\n// x\n")
        (self.repo / "tmp" / "new").mkdir()
        (self.repo / "tmp" / "new" / "n.go").write_text("package n\n")
        self._commit()
        res = self._update()
        self.assertEqual(res["mode"], "noop")
        self.assertEqual(self._logs(""), [])  # no triage, no re-plan
        self.assertEqual(self._ids(), {"1", "2", "2.1", "3"})
        self.assertEqual(dbm.get_state(self.db, "last_generated_sha"),
                         self._head())

    def test_metadata_only_no_parent_or_revdep_autodirty(self):
        (self.repo / "pkg" / "b" / "b.go").write_text(
            "package b\nfunc Hi() { /* changed */ }\n")
        self._commit()
        res = self._update()
        self.assertEqual(res["mode"], "incremental")
        self.assertEqual(res["regenerated"], ["2.1"])
        self.assertEqual(res["pages"], {"metadata": ["2.1"]})
        self.assertEqual(res["triage"], "ok")
        # The triage prompt saw page 2 (main.go imports pkg/b) as candidate.
        prompt = (self.out / ".dwwm" / "logs" /
                  "update-triage-a1.prompt.md").read_text()
        self.assertIn('- 2 "Core"', prompt.split("Candidate pages")[1]
                      .split("## New code")[0])
        # Update prompt carries the matched file and a reason.
        pp = (self.out / ".dwwm" / "logs" /
              "page-2.1-a1.prompt.md").read_text()
        # An existing, sound page is patched in place.
        self.assertIn("patch wiki page 2.1", pp)
        self.assertIn("Edit this file in place: `", pp)
        self.assertIn("- `pkg/b/b.go`", pp.split("Files changed since")[1])
        self.assertEqual(dbm.get_state(self.db, "last_generated_sha"),
                         self._head())
        self.assertIsNone(dbm.get_state(self.db, "pending_changes"))
        # update's stats carry the patch counters.
        st = res["stats"]
        self.assertEqual((st["patched"], st["rewritten"]), (1, 0))
        self.assertEqual(st["changed_lines"], 1)
        text = (self.out / "2-Core/2.1-PkgB.md").read_text()
        self.assertIn("Patched prose line", text)
        self.assertEqual(text.count("Generated by deepwiki-with-muse"), 1)
        self.assertIn(f"@ `{self._head()[:9]}`", text)

    def test_triage_related_honored_unknown_dropped(self):
        (self.repo / "pkg" / "b" / "b.go").write_text(
            "package b\nfunc Hi(x int) {}\n")
        self._commit()
        res = self._update(triage={"related": [
            {"id": "3", "reason": "README documents Hi()"},
            {"id": "99", "reason": "nope"}]})
        self.assertEqual(res["regenerated"], ["2.1", "3"])
        self.assertEqual(res["pages"]["agent"], ["3"])
        self.assertTrue(any("99" in w for w in res["triage_warnings"]))
        pp = (self.out / ".dwwm" / "logs" / "page-3-a1.prompt.md").read_text()
        self.assertIn("README documents Hi()", pp)

    def test_new_topdir_appends_page_without_renumbering(self):
        ex = self.repo / "examples"
        ex.mkdir()
        (ex / "demo.go").write_text("package main\nfunc main() {}\n")
        (self.repo / "pkg" / "b" / "extra.go").write_text("package b\n")
        self._commit()
        before = {r[0]: r[1] for r in self.db.execute(
            "SELECT id, file FROM pages")}
        res = self._update(triage={
            "new_pages": [
                {"parent": None, "title": "Examples Gallery", "kind": "leaf",
                 "sources": ["examples/demo.go"]},
                {"parent": "2.1", "title": "Extra Bits", "kind": "leaf",
                 "sources": ["pkg/b/extra.go", "not/indexed.go"]},
                {"parent": "2.1.9", "title": "Bad", "kind": "leaf",
                 "sources": ["examples/demo.go"]}]})
        self.assertEqual(res["pages"]["new"], ["2.1.1", "4"])
        self.assertEqual(res["pages"]["parent-of-new"], ["2.1"])
        self.assertEqual(res["regenerated"], ["2.1", "2.1.1", "4"])
        rows = {r[0]: r for r in self.db.execute(
            "SELECT id, file, parent, kind, status FROM pages")}
        # Existing pages keep their id and file.
        for pid, f in before.items():
            self.assertEqual(rows[pid][1], f)
        self.assertEqual(rows["4"][1], "4-Examples-Gallery.md")
        self.assertEqual(rows["2.1.1"][1], "2-Core/2.1-PkgB/2.1.1-Extra-Bits.md")
        self.assertEqual(rows["2.1"][3], "section")  # leaf promoted
        self.assertTrue(all(r[4] == "done" for r in rows.values()))
        self.assertTrue((self.out / "4-Examples-Gallery.md").is_file())
        # New pages use the fresh-page template, the parent the update one.
        self.assertIn("write wiki page 4", (
            self.out / ".dwwm/logs/page-4-a1.prompt.md").read_text())
        pp = (self.out / ".dwwm/logs/page-2.1-a1.prompt.md").read_text()
        self.assertIn("new child page 2.1.1", pp)
        st = json.loads((self.out / ".dwwm/structure.json").read_text())
        self.assertIn("4", {p["id"] for p in st["pages"]})
        self.assertEqual(res["uncovered_files"], [])

    def test_triage_failure_falls_back_to_metadata(self):
        (self.repo / "pkg" / "b" / "b.go").write_text(
            "package b\nfunc Hi() { /* c */ }\n")
        ex = self.repo / "examples"
        ex.mkdir()
        (ex / "demo.go").write_text("package main\n")
        self._commit()
        res = self._update(triage="invalid")
        self.assertEqual(res["triage"], "failed")
        self.assertEqual(self._logs("update-triage"),
                         ["update-triage-a1.log", "update-triage-a2.log"])
        self.assertEqual(res["regenerated"], ["2.1"])
        self.assertEqual(res["uncovered_files"], ["examples/demo.go"])
        self.assertEqual(self._ids(), {"1", "2", "2.1", "3"})
        # Uncovered code stays queued for the next triage.
        pend = json.loads(dbm.get_state(self.db, "pending_changes"))
        self.assertEqual(pend["added"], ["examples/demo.go"])
        res = self._update(triage={"new_pages": [
            {"parent": None, "title": "Examples", "kind": "leaf",
             "sources": ["examples/demo.go"]}]})
        self.assertEqual(res["regenerated"], ["4"])
        self.assertIsNone(dbm.get_state(self.db, "pending_changes"))

    def test_aborted_run_leaves_pending_for_next_update(self):
        (self.repo / "pkg" / "b" / "b.go").write_text(
            "package b\nfunc Hi() { /* c */ }\n")
        self._commit()
        base = dbm.get_state(self.db, "last_generated_sha")
        page = self.out / "2-Core/2.1-PkgB.md"
        original = page.read_text()
        res = self._update(DWWM_FAKE_PAGE_FAIL="1")
        self.assertEqual(res["stats"]["failed"], 1)
        self.assertEqual(page.read_text(), original)  # restored
        # Attempt 1 patched; the retry after a failed patch rewrites.
        logs = self.out / ".dwwm/logs"
        self.assertIn("Edit this file in place",
                      (logs / "page-2.1-a1.prompt.md").read_text())
        self.assertIn("Rewrite this file:",
                      (logs / "page-2.1-a2.prompt.md").read_text())
        self.assertEqual(dbm.get_state(self.db, "last_generated_sha"), base)
        self.assertEqual(self.db.execute(
            "SELECT status FROM pages WHERE id='2.1'").fetchone()[0],
            "failed")
        # Next update: no new changes, but the failed page is picked up
        # with its original feedback.
        res = self._update()
        self.assertEqual(res["regenerated"], ["2.1"])
        self.assertEqual(res["pages"], {"leftover-pending": ["2.1"]})
        pp = (self.out / ".dwwm/logs/page-2.1-a1.prompt.md").read_text()
        self.assertIn("- `pkg/b/b.go`", pp.split("Files changed since")[1])
        # A page that entered the run 'failed' is rewritten from the start
        # (no doomed patch repeated across updates).
        self.assertIn("Rewrite this file:", pp)
        self.assertEqual((res["stats"]["patched"],
                          res["stats"]["rewritten"]), (0, 1))
        self.assertEqual(dbm.get_state(self.db, "last_generated_sha"),
                         self._head())
        self.assertEqual(self._update(), {"mode": "noop"})

    def test_leftover_without_feedback_is_rewritten(self):
        """A page left 'pending' with no recorded change (e.g. after
        `generate --reset`) has nothing to patch from: rewrite (1a)."""
        self.db.execute("UPDATE pages SET status='pending' WHERE id='2.1'")
        self.db.commit()
        res = self._update()
        self.assertEqual(res["pages"], {"leftover-pending": ["2.1"]})
        self.assertEqual((res["stats"]["patched"],
                          res["stats"]["rewritten"]), (0, 1))
        pp = (self.out / ".dwwm/logs/page-2.1-a1.prompt.md").read_text()
        self.assertIn("Rewrite this file:", pp)

    def test_leftover_with_recorded_feedback_is_patched(self):
        """14j: a page left 'pending' by an interrupted update keeps its
        recorded feedback and is patched; the diff hint is bounded to it."""
        self.db.execute("UPDATE pages SET status='pending' WHERE id='2.1'")
        self.db.commit()
        dbm.set_state(self.db, "pending_feedback", json.dumps(
            {"2.1": {"files": ["pkg/b/b.go"], "reason": "b.go changed"}}))
        res = self._update()
        self.assertEqual(res["pages"], {"leftover-pending": ["2.1"]})
        self.assertEqual(res["stats"]["patched"], 1)
        pp = (self.out / ".dwwm/logs/page-2.1-a1.prompt.md").read_text()
        self.assertIn("Edit this file in place", pp)
        self.assertIn("b.go changed", pp)
        # Pages in this fixture carry no footer: no diff base.
        self.assertIn("No diff base is available", pp)

    def test_reason_only_patch_has_no_diff_command(self):
        """14d (H4): a patched page selected for a reason only (parent of a
        new child) gets no git diff command."""
        (self.repo / "pkg" / "b" / "extra.go").write_text("package b\n")
        self._commit()
        res = self._update(triage={"new_pages": [
            {"parent": "2", "title": "Extra", "kind": "leaf",
             "sources": ["pkg/b/extra.go"]}]})
        self.assertIn("2", res["pages"]["parent-of-new"])
        pp = (self.out / ".dwwm/logs/page-2-a1.prompt.md").read_text()
        self.assertIn("Edit this file in place", pp)
        self.assertIn("There is no code diff for this page", pp)
        self.assertNotIn("git diff ", pp)

    def test_previously_failed_page_selected_again_is_rewritten(self):
        """1b: a page 'failed' before this update, re-selected by a new
        change, is rewritten rather than patched."""
        self.db.execute("UPDATE pages SET status='failed' WHERE id='2.1'")
        self.db.commit()
        (self.repo / "pkg" / "b" / "b.go").write_text(
            "package b\nfunc Hi() { /* c */ }\n")
        self._commit()
        res = self._update()
        self.assertIn("2.1", res["regenerated"])
        pp = (self.out / ".dwwm/logs/page-2.1-a1.prompt.md").read_text()
        self.assertIn("Rewrite this file:", pp)
        self.assertEqual(res["stats"]["patched"], 0)

    def test_cli_update_rewrite_flag(self):
        """`dwwm update --rewrite` reaches generate as patch=False."""
        (self.repo / "pkg" / "b" / "b.go").write_text(
            "package b\nfunc Hi() { /* c */ }\n")
        self._commit()
        self.db.commit()
        rc = fr.drive_cli(["update", "--repo", str(self.repo), "--out",
                           str(self.out), "--rewrite"], self.out)
        self.assertIn(rc, (0, 1))  # 1 = verify findings, not a crash
        pp = (self.out / ".dwwm/logs/page-2.1-a1.prompt.md").read_text()
        self.assertIn("refresh wiki page 2.1", pp)
        self.assertIn("Rewrite this file:", pp)
        self.assertNotIn("Edit this file in place", pp)

    def test_crash_during_triage_keeps_changes(self):
        (self.repo / "pkg" / "b" / "b.go").write_text(
            "package b\nfunc Hi() { /* c */ }\n")
        self._commit()
        with mock.patch.object(updater, "triage",
                               side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._update()
        pend = json.loads(dbm.get_state(self.db, "pending_changes"))
        self.assertEqual(pend["changed"], ["pkg/b/b.go"])
        # The rescan already absorbed the hash change; the persisted set
        # still drives the next run.
        res = self._update()
        self.assertEqual(res["regenerated"], ["2.1"])

    def test_remove_page_refreshes_linkers(self):
        (self.repo / "pkg" / "b" / "b.go").unlink()
        (self.repo / "main.go").write_text("package main\nfunc main() {}\n")
        self._commit()
        res = self._update(triage={"remove": [
            {"id": "2.1", "reason": "pkg/b deleted"},
            {"id": "3", "reason": "not deleted"}]})
        self.assertEqual(res["pages"]["removed"], ["2.1"])
        self.assertIn("2", res["pages"]["linker"])
        self.assertNotIn("2.1", res["regenerated"])
        self.assertIn("2", res["regenerated"])
        self.assertEqual(self._ids(), {"1", "2", "3"})
        self.assertFalse((self.out / "2-Core/2.1-PkgB.md").exists())
        self.assertTrue(any("'3'" in w for w in res["triage_warnings"]))

    def test_standalone_scan_does_not_hide_changes(self):
        (self.repo / "pkg" / "b" / "b.go").write_text(
            "package b\nfunc Hi() { /* c */ }\n")
        self._commit()
        indexer.scan(self.repo, self.db, out_dir=self.out, excludes={"tmp"})
        res = self._update()
        self.assertEqual(res["regenerated"], ["2.1"])


if __name__ == "__main__":
    unittest.main()
