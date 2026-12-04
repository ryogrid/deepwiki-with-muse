import tempfile
import unittest
from pathlib import Path

from dwwm import db as dbm, planner


def _db(tmpdir):
    return dbm.open_db(Path(tmpdir) / "out")


class ValidateStructureTest(unittest.TestCase):
    def _valid(self):
        return {"pages": [
            {"id": "1", "title": "Overview", "file": "1-Overview.md",
             "parent": None, "kind": "index", "sources": []},
            {"id": "2", "title": "Core", "file": "2-Core.md",
             "parent": None, "kind": "section", "sources": ["a.go"]},
            {"id": "2.1", "title": "Sub", "file": "2-Core/2.1-Sub.md",
             "parent": "2", "kind": "leaf", "sources": ["b.go"]},
        ]}

    def test_valid(self):
        self.assertEqual(planner.validate_structure(self._valid()), [])

    def test_missing_key(self):
        obj = self._valid()
        del obj["pages"][0]["title"]
        errs = planner.validate_structure(obj)
        self.assertTrue(any("missing 'title'" in e for e in errs))

    def test_duplicate_id(self):
        obj = self._valid()
        obj["pages"].append(dict(obj["pages"][1]))
        errs = planner.validate_structure(obj)
        self.assertTrue(any("duplicate id" in e for e in errs))

    def test_bad_parent(self):
        obj = self._valid()
        obj["pages"][2]["parent"] = "99"
        errs = planner.validate_structure(obj)
        self.assertTrue(any("parent" in e for e in errs))

    def test_too_deep(self):
        obj = self._valid()
        obj["pages"].append({"id": "2.1.1.1", "title": "x",
                             "file": "x.md", "parent": "2.1",
                             "kind": "leaf", "sources": []})
        errs = planner.validate_structure(obj)
        self.assertTrue(any("deeper than" in e for e in errs))

    def test_empty(self):
        self.assertTrue(planner.validate_structure({"pages": []}))
        self.assertTrue(planner.validate_structure({}))


class FallbackPlanTest(unittest.TestCase):
    def test_fallback_groups_by_topdir(self):
        with tempfile.TemporaryDirectory() as d:
            db = _db(d)
            for p in ("cmd/x/main.go", "internal/a/a.go",
                      "internal/a/b.go", "README.md"):
                db.execute(
                    "INSERT INTO files(path,lang,sha256,bytes,lines) "
                    "VALUES(?,?,?,?,?)", (p, "go", "x", 1, 1))
            db.commit()
            obj = planner.fallback_plan(db)
            titles = [p["title"] for p in obj["pages"]]
            self.assertIn("cmd", titles)
            self.assertIn("internal", titles)
            errs = planner.validate_structure(obj)
            self.assertEqual(errs, [])
            db.close()


class RenderIndexTest(unittest.TestCase):
    def test_index_tree(self):
        with tempfile.TemporaryDirectory() as d:
            db = _db(d)
            planner.apply_structure(db, {"pages": [
                {"id": "1", "title": "Overview", "file": "1-Overview.md",
                 "parent": None, "kind": "index", "sources": []},
                {"id": "2", "title": "Core", "file": "2-Core.md",
                 "parent": None, "kind": "section", "sources": []},
                {"id": "2.1", "title": "Sub", "file": "2-Core/2.1-Sub.md",
                 "parent": "2", "kind": "leaf", "sources": []},
            ]})
            out = Path(d) / "out"
            readme = planner.render_index(db, out, "myrepo")
            text = readme.read_text()
            self.assertIn("[1 Overview](1-Overview.md)", text)
            self.assertIn("  - [2.1 Sub](2-Core/2.1-Sub.md)", text)
            db.close()


class TestFileExclusionTest(unittest.TestCase):
    def test_plan_and_stale_rows_never_yield_go_tests(self):
        import tempfile
        from dwwm import db as dbm
        with tempfile.TemporaryDirectory() as d:
            db = dbm.open_db(Path(d) / "out")
            planner.apply_structure(db, {"pages": [
                {"id": "1", "title": "I", "file": "1-I.md", "parent": None,
                 "kind": "index", "sources": ["a.go", "a_test.go"]}]})
            self.assertEqual(dbm.page_sources(db, "1"), ["a.go"])
            # A row recorded before the rule (no rescan yet) is hidden too.
            db.execute("INSERT INTO page_sources VALUES('1','b_test.go')")
            self.assertEqual(dbm.page_sources(db, "1"), ["a.go"])
            db.close()

if __name__ == "__main__":
    unittest.main()


class PlanAgentFailureTest(unittest.TestCase):
    """A planning subagent that never completes an attempt (it reports
    an error on every packet) must abort the plan instead of persisting
    a directory-based fallback a later run resumes."""

    def _run(self, env):
        import os
        from unittest import mock
        import fake_responder as fr
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out"
            repo = Path(d) / "repo"
            repo.mkdir()
            db = dbm.open_db(out)
            db.execute("INSERT INTO files(path, lang, sha256) VALUES('a/x.go','go','0')")
            db.commit()
            with mock.patch.dict(os.environ, env), \
                    mock.patch("dwwm.gitutil.blob_base", return_value=None), \
                    mock.patch("dwwm.gitutil.head_sha", return_value=None):
                try:
                    return fr.drive_call(planner.plan, out, repo, out, db), \
                        (out / ".dwwm" / "structure.json").exists()
                finally:
                    db.close()

    def test_agent_error_raises_without_fallback(self):
        with self.assertRaises(planner.PlanError):
            self._run({"DWWM_FAKE_PLAN_FAIL": "1"})

    def test_bad_output_still_falls_back(self):
        obj, written = self._run({"DWWM_FAKE_PLAN_INVALID": "1"})
        self.assertTrue(written)
        self.assertEqual(obj["pages"][0]["kind"], "index")
