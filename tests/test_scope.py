"""Source scope (`--include`): what is indexed, what the packets say, and
that later runs and updates stay inside the scope."""

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import fake_responder as fr
from dwwm import cli, db as dbm, scope, tasks


class ScopePathTest(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(
            scope.normalize(["./src/", "src", "a//b", "x/../Makefile"]),
            ["Makefile", "a/b", "src"])
        self.assertEqual(scope.normalize(["src", "."]), [])
        for bad in ("", " ", "/etc", "..", "../other", "src/../../x"):
            with self.assertRaises(scope.ScopeError, msg=bad):
                scope.normalize([bad])

    def test_contains(self):
        inc = ["Makefile", "pkg/a"]
        for p in ("Makefile", "pkg/a", "pkg/a/x.go", Path("pkg/a/b/c.go")):
            self.assertTrue(scope.contains(p, inc), p)
        for p in ("Makefile.am", "pkg", "pkg/ab/x.go", "sub/Makefile"):
            self.assertFalse(scope.contains(p, inc), p)
        self.assertTrue(scope.contains("anything", []))

    def test_page_errors(self):
        base = "https://github.com/o/r"
        text = (f"# T\n<details>\n\n- [a]({base}/blob/abc/src/a.go#L3)\n"
                "- [b](docs/b.md)\n- [c](my%20src/c.go)\n\n</details>\n\n"
                f"[d]({base}/blob/abc/README.md) and `{base}/tree/abc/src`.\n"
                "[e](https://github.com/other/x/blob/abc/README.md)\n")
        with mock.patch("dwwm.gitutil.blob_base",
                        return_value=f"{base}/blob/abc"):
            errs = scope.page_errors(text, ["my src", "src"], "/repo")
            self.assertEqual(scope.page_errors(text, [], "/repo"), [])
        self.assertEqual([e.split("'")[1] for e in errs],
                         ["README.md", "docs/b.md"])


class ScopedWikiTest(unittest.TestCase):
    """The fake pages cite main.go, so main.go is always in scope."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.repo = Path(self.dir.name) / "repo"
        self.out = Path(self.dir.name) / "out"
        for f, text in {
                "go.mod": "module example.com/secretmod\n",
                "README.md": "# readme-marker\n",
                "main.go": "package main\nfunc main() {}\n",
                "util.go": "package main\nfunc u() {}\n",
                "docs/design.md": "# design\n",
                "src/core.go": "package core\n",
                "vendor/v.go": "package v\n"}.items():
            p = self.repo / f
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        self._git("init", "-q")
        self._commit()

    def tearDown(self):
        self.dir.cleanup()

    def _git(self, *args):
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.email=t@t",
                        "-c", "user.name=t", *args], capture_output=True,
                       check=True)

    def _commit(self, files=None):
        for f, text in (files or {}).items():
            (self.repo / f).write_text(text)
        self._git("add", "-A")
        self._git("commit", "-qm", "c")

    def _cli(self, cmd, *args, drive=True, **env):
        """Returns (exit code, stdout, stderr)."""
        argv = [cmd, "--repo", str(self.repo), "--out", str(self.out), *args]
        o, e = io.StringIO(), io.StringIO()
        with redirect_stdout(o), redirect_stderr(e), \
                mock.patch.dict(os.environ, env):
            rc = fr.drive_cli(argv, self.out) if drive else cli.main(argv)
        return rc, o.getvalue(), e.getvalue()

    def _ok(self, *args, **kw):
        rc, out, err = self._cli(*args, **kw)
        self.assertEqual(rc, 0, out + err)
        return out

    def _query(self, sql):
        db = dbm.open_db(self.out)
        try:
            return db.execute(sql).fetchall()
        finally:
            db.close()

    def _files(self):
        return {r[0] for r in self._query("SELECT path FROM files")}

    def _scope(self):
        db = dbm.open_db(self.out)
        try:
            return scope.saved(db)
        finally:
            db.close()

    def _attempts(self):
        return dict(self._query("SELECT id, attempts FROM pages"))

    def _prompts(self):
        return {p.name.removesuffix(".prompt.md"): p.read_text() for p in
                (self.out / ".dwwm" / "logs").glob("*.prompt.md")}

    def _clear_logs(self):
        for p in (self.out / ".dwwm" / "logs").iterdir():
            p.unlink()

    # --- fresh run ---------------------------------------------------------

    def test_fresh_run_stays_in_scope(self):
        self._ok("run", "--include", "./src/", "--include", "main.go")
        self.assertEqual(self._scope(), ["main.go", "src"])
        self.assertEqual(self._files(), {"main.go", "src/core.go"})
        # The plan named util.go too; it is outside the scope.
        self.assertEqual({r[0] for r in self._query(
            "SELECT src FROM page_sources")}, {"main.go"})
        prompts = self._prompts()
        self.assertIn("plan-a1", prompts)
        self.assertIn("page-2.1-a1", prompts)
        for name, text in prompts.items():
            self.assertIn("## Source scope", text, name)
            self.assertIn("- `main.go`\n- `src`\n", text, name)
            for outside in ("util.go", "readme-marker", "secretmod",
                            "design.md"):
                self.assertNotIn(outside, text, name)

    def test_unscoped_prompts_and_state_unchanged(self):
        self._ok("run")
        self.assertIn("util.go", self._files())
        self.assertEqual(self._query(
            "SELECT 1 FROM state WHERE key='includes'"), [])
        for name, text in self._prompts().items():
            self.assertNotIn("Source scope", text, name)
        self.assertIn("readme-marker", self._prompts()["plan-a1"])

    def test_japanese_rule(self):
        self._ok("run", "--include", "main.go", "--lang", "ja")
        for name, text in self._prompts().items():
            self.assertIn("## 参照範囲", text, name)
            self.assertIn("- `main.go`\n", text, name)

    def test_page_naming_an_outside_file_is_retried(self):
        rc, _, _ = self._cli("run", "--include", "src")
        self.assertNotEqual(rc, 0)  # every fake page cites main.go
        self.assertIn("'main.go' is outside the wiki's source scope",
                      self._prompts()["page-2.1-a2"])

    def test_bad_include_is_an_error(self):
        for bad in ("../x", "scr", "vendor"):
            rc, _, err = self._cli("run", "--include", "main.go",
                                   "--include", bad, drive=False)
            self.assertEqual(rc, 2, bad)
            self.assertIn(bad, err)
        self.assertEqual((self._scope(), self._files()), ([], set()))
        # `update` never changes the scope, so it refuses the option.
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["update", "--repo", "r", "--out", "o",
                      "--include", "src"])

    # --- later runs ----------------------------------------------------------

    def test_update_keeps_the_scope(self):
        self._ok("run", "--include", "main.go", "--include", "src")
        self._clear_logs()
        # Delivered wikis carry their state only as wiki.db.b64.
        (self.out / ".dwwm" / "wiki.db").unlink()
        # Changed, added and deleted files outside: nothing to do.
        (self.repo / "docs" / "design.md").unlink()
        self._commit({"README.md": "# new\n", "util.go": "package main\n",
                      "docs/more.go": "package docs\n"})
        self.assertIn('"noop"', self._ok("update"))
        self.assertEqual(self._prompts(), {})
        self.assertEqual(self._files(), {"main.go", "src/core.go"})
        # A commit touching both sides refreshes from the inside only.
        self._commit({"main.go": "package main\nfunc main() { x() }\n",
                      "src/new.go": "package core\n",
                      "util.go": "package main\nfunc u3() {}\n",
                      "docs/again.go": "package docs\n"})
        out = self._ok("update", DWWM_FAKE_TRIAGE=json.dumps({"new_pages": [
            {"parent": None, "title": "New", "kind": "leaf",
             "sources": ["src/new.go", "docs/again.go"]}]}))
        self.assertIn('"mode": "incremental"', out)
        self.assertEqual(self._files(),
                         {"main.go", "src/core.go", "src/new.go"})
        prompts = self._prompts()
        self.assertTrue({"update-triage-a1", "page-2.1-a1", "page-3-a1"}
                        <= set(prompts))
        self.assertIn("Edit this file in place", prompts["page-2.1-a1"])
        for name, text in prompts.items():
            self.assertIn("## Source scope", text, name)
            for outside in ("`util.go`", "docs/again.go", "docs/more.go"):
                self.assertNotIn(outside, text, name)

    def test_run_without_include_keeps_the_scope(self):
        self._ok("run", "--include", "main.go")
        self._ok("run")
        self.assertEqual(self._scope(), ["main.go"])
        self.assertEqual(self._files(), {"main.go"})
        self.assertEqual(set(self._attempts().values()), {0})

    def test_vanished_scope_path_only_warns(self):
        self._ok("run", "--include", "main.go", "--include", "src")
        (self.repo / "src" / "core.go").unlink()
        self._commit()
        rc, _, err = self._cli("update")
        self.assertEqual(rc, 0)
        self.assertIn("no indexable file under --include src", err)

    # --- changing the scope ----------------------------------------------------

    def test_narrowing_regenerates_only_pages_left_outside(self):
        self._ok("run")
        db = dbm.open_db(self.out)
        db.execute("INSERT INTO page_sources VALUES('2.1','util.go')")
        db.commit()
        db.close()
        self._clear_logs()
        out = self._ok("run", "--include", "main.go")
        self.assertIn("scope: 1 page(s)", out)
        self.assertEqual(self._attempts(), {"1": 0, "2": 0, "2.1": 1})
        self.assertEqual({r[0] for r in self._query(
            "SELECT src FROM page_sources")}, {"main.go"})
        self.assertIn('"noop"', self._ok("update"))

    def test_dot_returns_to_the_whole_repository(self):
        self._ok("run", "--include", "main.go")
        self._ok("run", "--include", ".")
        self.assertEqual(self._scope(), [])
        self.assertIn("util.go", self._files())
        self.assertIn('"noop"', self._ok("update"))

    def test_scan_does_not_change_an_existing_wiki(self):
        self._ok("run", "--include", "main.go")
        rc, _, err = self._cli("scan", "--include", "src", drive=False)
        self.assertEqual(rc, 2)
        self.assertIn("run --include", err)
        self._ok("scan", "--include", "main.go", drive=False)
        self.assertEqual(self._scope(), ["main.go"])

    def test_scope_is_fixed_while_a_run_is_in_progress(self):
        args = ("run", "--include", "main.go")
        self.assertEqual(self._cli(*args, drive=False)[0],
                         tasks.EXIT_PENDING)
        rc, _, err = self._cli("run", "--include", "src", drive=False)
        self.assertEqual(rc, 2)
        self.assertIn("in progress", err)
        self._ok(*args)  # the same command resumes

    def test_dry_run_previews_without_saving(self):
        out = self._ok("run", "--include", "src", "--dry-run", drive=False)
        self.assertIn("scan: 1 files", out)
        self.assertEqual((self._scope(), self._files()), ([], set()))
        self._ok("run")
        out = self._ok("run", "--include", "src", "--dry-run", drive=False)
        self.assertIn("2.1", out.split("queue:")[1])
        self.assertEqual(self._scope(), [])
        self.assertIn("util.go", self._files())
        self.assertIn('"noop"', self._ok("update"))

    def test_verify_reports_outside_files(self):
        self._ok("run", "--include", "main.go")
        page = self.out / "2-Core.md"
        page.write_text(page.read_text().replace(
            "](main.go)", "](util.go)", 1))
        rc, out, _ = self._cli("verify", drive=False)
        self.assertEqual(rc, 1)
        self.assertIn("2: 'util.go' is outside", out)


if __name__ == "__main__":
    unittest.main()
