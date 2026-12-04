import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fake_responder as fr
from dwwm import db as dbm, generator, indexer, planner

PAGE = """# Title

<details>
<summary>Relevant source files</summary>

- [`a.go`](a.go)

</details>

""" + "\n".join(f"prose line {i}" for i in range(30)) + """

```mermaid
flowchart TD
    A["x"] --> B["y"]
```

Sources:
- a.go
"""


def make_repo(d):
    repo = Path(d) / "repo"
    repo.mkdir()
    (repo / "go.mod").write_text("module example.com/t\n\ngo 1.22\n")
    (repo / "main.go").write_text("package main\nfunc main() {}\n")
    (repo / "util.go").write_text("package main\nfunc u() {}\n")
    subprocess.run(["git", "-C", str(repo), "init", "-q"],
                   capture_output=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t",
                    "-c", "user.name=t", "add", "-A"], capture_output=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t",
                    "-c", "user.name=t", "commit", "-qm", "i"],
                   capture_output=True)
    return repo


class ValidatePageTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.f = Path(self.dir.name) / "p.md"
        self.page = {"id": "1", "title": "T", "kind": "leaf"}

    def tearDown(self):
        self.dir.cleanup()

    def test_valid(self):
        self.f.write_text(PAGE)
        self.assertEqual(generator.validate_page(self.f, self.page), [])

    def test_missing(self):
        self.assertTrue(generator.validate_page(self.f, self.page))

    def test_too_short(self):
        self.f.write_text("# T\n\n<details>x</details>\n```mermaid\na\n```\n")
        errs = generator.validate_page(self.f, self.page)
        self.assertTrue(any("too short" in e for e in errs))

    def test_no_mermaid(self):
        self.f.write_text(PAGE.replace("```mermaid", "```text"))
        errs = generator.validate_page(self.f, self.page)
        self.assertTrue(any("mermaid" in e for e in errs))

    def test_unbalanced_fence(self):
        self.f.write_text(PAGE + "\n```\n")
        errs = generator.validate_page(self.f, self.page)
        self.assertTrue(any("unbalanced" in e for e in errs))

    def test_no_details(self):
        self.f.write_text(PAGE.replace("<details>", "<div>")
                          .replace("</details>", "</div>"))
        errs = generator.validate_page(self.f, self.page)
        self.assertTrue(any("details" in e for e in errs))

    def test_wiki_page_url_link_rejected(self):
        root = Path(self.dir.name).resolve()
        (root / "sec").mkdir(exist_ok=True)
        other = root / "2-Other.md"
        other.write_text("# O\n")
        page = {**self.page, "file": "sec/1.1-T.md"}
        f = root / "sec" / "1.1-T.md"
        planned = {str(f), str(other)}
        base = "https://github.com/o/r/blob/main/wiki/2-Other.md"
        f.write_text(PAGE + f"\nSee [other]({base}).\n")
        errs = generator.validate_page(f, page, planned)
        self.assertTrue(any("relative path" in e for e in errs), errs)
        f.write_text(PAGE + "\nSee [other](../2-Other.md).\n")
        self.assertEqual(generator.validate_page(f, page, planned), [])
        # A URL to a repo markdown file is not a wiki page link.
        f.write_text(PAGE + "\nSee [d](https://github.com/o/r/blob/x/docs/a.md).\n")
        self.assertEqual(generator.validate_page(f, page, planned), [])


class PageOrderTest(unittest.TestCase):
    def test_post_order_index_last(self):
        with tempfile.TemporaryDirectory() as d:
            db = dbm.open_db(Path(d) / "o")
            planner.apply_structure(db, {"pages": [
                {"id": "1", "title": "Idx", "file": "1.md", "parent": None,
                 "kind": "index", "sources": []},
                {"id": "2", "title": "S", "file": "2.md", "parent": None,
                 "kind": "section", "sources": []},
                {"id": "2.2", "title": "b", "file": "2/2.2.md",
                 "parent": "2", "kind": "leaf", "sources": []},
                {"id": "2.1", "title": "a", "file": "2/2.1.md",
                 "parent": "2", "kind": "leaf", "sources": []},
            ]})
            self.assertEqual(generator.page_order(db),
                             ["2.1", "2.2", "2", "1"])
            db.close()


class MaxPagesTest(unittest.TestCase):
    """--max-pages must truncate breadth-first: index + sections survive."""

    def test_bfs_truncation(self):
        with tempfile.TemporaryDirectory() as d:
            repo = make_repo(d)
            out = Path(d) / "out"
            db = dbm.open_db(out)
            planner.apply_structure(db, {"pages": [
                {"id": "1", "title": "Idx", "file": "1-Idx.md",
                 "parent": None, "kind": "index", "sources": []},
                {"id": "2", "title": "S2", "file": "2-S.md",
                 "parent": None, "kind": "section", "sources": []},
                {"id": "2.1", "title": "a", "file": "2-S/2.1-a.md",
                 "parent": "2", "kind": "leaf", "sources": []},
                {"id": "3", "title": "S3", "file": "3-S.md",
                 "parent": None, "kind": "section", "sources": []},
                {"id": "3.1", "title": "b", "file": "3-S/3.1-b.md",
                 "parent": "3", "kind": "leaf", "sources": []},
            ]})
            stats = generator.generate(repo, out, db,
                                       max_pages=3, dry_run=True)
            # BFS keep-set {1,2,3}; post-order generation -> [2,3,1].
            self.assertEqual(stats["queue"], ["2", "3", "1"])
            self.assertIn("1", stats["queue"])  # index not dropped
            db.close()


class GenerateEndToEndTest(unittest.TestCase):
    def test_generate_with_stub_agent(self):
        with tempfile.TemporaryDirectory() as d:
            repo = make_repo(d)
            out = Path(d) / "out"
            db = dbm.open_db(out)
            indexer.scan(repo, db, out_dir=out)
            planner.apply_structure(db, {"pages": [
                {"id": "1", "title": "Overview", "file": "1-Overview.md",
                 "parent": None, "kind": "index", "sources": ["main.go"]},
                {"id": "2", "title": "Core", "file": "2-Core.md",
                 "parent": None, "kind": "section", "sources": ["main.go"]},
                {"id": "2.1", "title": "Main", "file": "2-Core/2.1-Main.md",
                 "parent": "2", "kind": "leaf",
                 "sources": ["main.go", "util.go"]},
            ]})
            stats = fr.drive_call(generator.generate, out, repo, out, db)
            self.assertEqual(stats["done"], 3)
            self.assertFalse(stats["aborted"])
            for f in ("1-Overview.md", "2-Core.md", "2-Core/2.1-Main.md"):
                self.assertTrue((out / f).is_file(), f)
            # page_sources reparsed from written <details> block.
            srcs = dbm.page_sources(db, "2.1")
            self.assertIn("main.go", srcs)
            db.close()

    def test_pages_stamped_with_short_sha(self):
        with tempfile.TemporaryDirectory() as d:
            repo = make_repo(d)
            out = Path(d) / "out"
            db = dbm.open_db(out)
            dbm.set_state(db, "repo_root", str(repo))
            indexer.scan(repo, db, out_dir=out)
            planner.apply_structure(db, {"pages": [
                {"id": "1", "title": "Overview", "file": "1-Overview.md",
                 "parent": None, "kind": "index", "sources": ["main.go"]},
            ]})
            stats = fr.drive_call(generator.generate, out, repo, out, db)
            self.assertEqual(stats["done"], 1)
            text = (out / "1-Overview.md").read_text()
            sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                capture_output=True, text=True).stdout.strip()
            self.assertIn(f"@ `{sha[:9]}`", text)
            self.assertIn("Generated by deepwiki-with-muse", text)
            db.close()

    def test_failed_attempt_is_deferred_then_retried(self):
        """A page that fails validation goes to the back of the queue and is
        retried with the error feedback — not retried in place."""
        with tempfile.TemporaryDirectory() as d:
            repo = make_repo(d)
            out = Path(d) / "out"
            db = dbm.open_db(out)
            indexer.scan(repo, db, out_dir=out)
            planner.apply_structure(db, {"pages": [
                {"id": "1", "title": "Overview", "file": "1-Overview.md",
                 "parent": None, "kind": "index", "sources": ["main.go"]},
                {"id": "2", "title": "Core", "file": "2-Core.md",
                 "parent": None, "kind": "section", "sources": ["main.go"]},
                {"id": "2.1", "title": "Main", "file": "2-Core/2.1-Main.md",
                 "parent": "2", "kind": "leaf", "sources": ["main.go"]},
            ]})
            env = {"DWWM_FAKE_FLAKY": "1"}
            with mock.patch.dict(os.environ, env):
                stats = fr.drive_call(generator.generate, out,
                                      repo, out, db)
            # Every page failed once (deferred) then succeeded on requeue.
            self.assertEqual(stats["done"], 3)
            self.assertEqual(stats["failed"], 0)
            self.assertEqual(stats["deferred"], 3)
            self.assertFalse(stats["aborted"])
            for f in ("1-Overview.md", "2-Core.md", "2-Core/2.1-Main.md"):
                self.assertTrue((out / f).is_file(), f)
            db.close()


class CliPinTest(unittest.TestCase):
    """The CLI pin path: `dwwm scan` should create a detached worktree at
    the target commit, index it, and clean up."""

    def test_scan_pins_and_cleans_up(self):
        from dwwm import cli, gitutil
        with tempfile.TemporaryDirectory() as d:
            repo = make_repo(d)
            old_sha = gitutil.head_sha(repo)
            # Advance HEAD so the pin is observable.
            (repo / "newer.go").write_text("package main\nfunc n() {}\n")
            subprocess.run(["git", "-C", str(repo), "-c",
                            "user.email=t@t", "-c", "user.name=t",
                            "add", "-A"], capture_output=True)
            subprocess.run(["git", "-C", str(repo), "-c",
                            "user.email=t@t", "-c", "user.name=t",
                            "commit", "-qm", "c2"], capture_output=True)
            out = Path(d) / "out"
            rc = cli.main(["scan", "--repo", str(repo), "--out", str(out),
                           "--at", old_sha])
            self.assertEqual(rc, 0)
            # Worktree removed; nothing left under .dwwm except state.
            self.assertFalse((out / ".dwwm" / "worktree").exists())
            db = dbm.open_db(out)
            # The pinned tree lacks newer.go.
            self.assertIsNone(db.execute(
                "SELECT 1 FROM files WHERE path='newer.go'").fetchone())
            self.assertIsNotNone(db.execute(
                "SELECT 1 FROM files WHERE path='main.go'").fetchone())
            self.assertEqual(dbm.get_state(db, "last_scanned_sha"), old_sha)
            self.assertEqual(dbm.get_state(db, "pinned_sha"), old_sha)
            db.close()

    def test_bad_at_is_an_error(self):
        from dwwm import cli
        with tempfile.TemporaryDirectory() as d:
            repo = make_repo(d)
            rc = cli.main(["scan", "--repo", str(repo), "--out",
                           str(Path(d) / "out"), "--at", "nonexistent-ref"])
            self.assertEqual(rc, 2)

    def test_generate_reset_regenerates_done_pages(self):
        """--reset forces every page back to pending so the whole tree
        regenerates on the existing plan (prompt/tooling changes)."""
        from dwwm import cli
        with tempfile.TemporaryDirectory() as d:
            repo = make_repo(d)
            out = Path(d) / "out"
            db = dbm.open_db(out)
            dbm.set_state(db, "repo_root", str(repo))
            indexer.scan(repo, db, out_dir=out)
            planner.apply_structure(db, {"pages": [
                {"id": "1", "title": "Overview", "file": "1-Overview.md",
                 "parent": None, "kind": "index", "sources": ["main.go"]},
            ]})
            db.execute("UPDATE pages SET status='done'")
            db.commit()
            db.close()
            rc = fr.drive_cli(["generate", "--repo", str(repo),
                               "--out", str(out), "--reset"], out)
            self.assertEqual(rc, 0)
            # Without --reset the 'done' page would have been skipped and
            # the file never written.
            self.assertTrue((out / "1-Overview.md").is_file())
            db = dbm.open_db(out)
            self.assertEqual(db.execute(
                "SELECT status FROM pages WHERE id='1'").fetchone()[0],
                "done")
            db.close()

    def test_generate_dry_run_reset_leaves_pages_done(self):
        """--dry-run is a read-only queue preview: --reset must not flip
        page statuses underneath it."""
        from dwwm import cli
        with tempfile.TemporaryDirectory() as d:
            repo = make_repo(d)
            out = Path(d) / "out"
            db = dbm.open_db(out)
            dbm.set_state(db, "repo_root", str(repo))
            indexer.scan(repo, db, out_dir=out)
            planner.apply_structure(db, {"pages": [
                {"id": "1", "title": "Overview", "file": "1-Overview.md",
                 "parent": None, "kind": "index", "sources": ["main.go"]},
            ]})
            db.execute("UPDATE pages SET status='done'")
            db.commit()
            db.close()
            rc = cli.main(["generate", "--repo", str(repo),
                           "--out", str(out), "--reset", "--dry-run"])
            self.assertEqual(rc, 0)
            db = dbm.open_db(out)
            self.assertEqual(db.execute(
                "SELECT status FROM pages WHERE id='1'").fetchone()[0],
                "done")
            db.close()

    def _run(self, repo, out, *extra):
        return fr.drive_cli(["run", "--repo", str(repo), "--out",
                             str(out), *extra], out)

    def _attempts(self, out):
        db = dbm.open_db(out)
        rows = dict(db.execute("SELECT id, attempts FROM pages"))
        db.close()
        return rows

    def test_rerun_keeps_pages_unless_their_sources_changed(self):
        """`run` on an existing wiki re-plans with carry-over: unchanged
        pages are not regenerated, but kept pages whose recorded sources
        changed since the last scan are."""
        with tempfile.TemporaryDirectory() as d:
            repo = make_repo(d)
            out = Path(d) / "out"
            self.assertEqual(self._run(repo, out), 0)
            # util.go is covered by no page (fake pages cite main.go only).
            (repo / "util.go").write_text("package main\nfunc u2() {}\n")
            subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t",
                            "-c", "user.name=t", "commit", "-qam", "u"],
                           capture_output=True)
            self.assertEqual(self._run(repo, out), 0)
            self.assertEqual(set(self._attempts(out).values()), {0})
            (repo / "main.go").write_text("package main\nfunc main() {1}\n")
            subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t",
                            "-c", "user.name=t", "commit", "-qam", "m"],
                           capture_output=True)
            self.assertEqual(self._run(repo, out), 0)
            self.assertTrue(all(a >= 1 for a in
                                self._attempts(out).values()))

    def test_run_dry_run_on_existing_wiki_does_not_replan(self):
        with tempfile.TemporaryDirectory() as d:
            repo = make_repo(d)
            out = Path(d) / "out"
            self.assertEqual(self._run(repo, out), 0)
            before = sorted(p.relative_to(out) for p in out.rglob("*.md")
                            if ".dwwm" not in p.parts)
            from dwwm import cli
            # A dry run issues no packets, so nothing needs fulfilling.
            rc = cli.main(["run", "--repo", str(repo), "--out",
                           str(out), "--dry-run"])
            self.assertEqual(rc, 0)
            after = sorted(p.relative_to(out) for p in out.rglob("*.md")
                           if ".dwwm" not in p.parts)
            self.assertEqual(before, after)


    def test_record_page_sources_skips_go_tests(self):
        with tempfile.TemporaryDirectory() as d:
            db = dbm.open_db(Path(d) / "out")
            page = Path(d) / "p.md"
            page.write_text("# P\n\n<details>\n\n- [`a.go`](a.go)\n"
                            "- [`a_test.go`](a_test.go)\n\n</details>\n")
            generator.record_page_sources(page, "1", db)
            self.assertEqual(dbm.page_sources(db, "1"), ["a.go"])
            db.close()

if __name__ == "__main__":
    unittest.main()
