import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dwwm import carryover, db as dbm, planner


def P(pid, title, file, parent=None, kind="leaf", sources=()):
    return {"id": pid, "title": title, "file": file, "parent": parent,
            "kind": kind, "sources": list(sources)}


OLD = [
    P("1", "Overview", "1-Overview.md", kind="index"),
    P("2", "Storage", "2-Storage.md", kind="section", sources=["s.go"]),
    P("2.1", "Tuple Codec", "2-Storage/2.1-Tuple-Codec.md", "2",
      sources=["planner-guess.go"]),
    P("3", "Recovery", "3-Recovery.md", sources=["r.go"]),
]

# A new section inserted at 2 shifts every later number.
NEW = [
    P("1", "Overview", "1-Overview.md", kind="index"),
    P("2", "Parser", "2-Parser.md", sources=["p.go"]),
    P("3", "Storage", "3-Storage.md", kind="section"),
    P("3.1", "Tuple Codec", "3-Storage/3.1-Tuple-Codec.md", "3",
      sources=["other.go"]),
    P("4", "Recovery", "4-Recovery.md"),
]


class CarryOverTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.out = Path(self.dir.name) / "out"
        self.db = dbm.open_db(self.out)

    def tearDown(self):
        self.db.close()
        self.dir.cleanup()

    def _seed(self, pages, bodies=None):
        planner.apply_structure(self.db, {"pages": pages})
        self.db.execute("UPDATE pages SET status='done'")
        # Recorded <details> sources differ from the planner's guess.
        self.db.execute("INSERT INTO page_sources VALUES('2.1','real.go')")
        self.db.commit()
        bodies = bodies or {}
        for p in pages:
            f = self.out / p["file"]
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(bodies.get(p["id"], f"# {p['title']}\n"))
        (self.out / "README.md").write_text("index\n")

    def _replan(self, pages):
        snap = carryover.snapshot(self.db)
        planner.apply_structure(self.db, {"pages": pages})
        return carryover.carry_over(self.db, self.out, snap)

    def _status(self):
        return {p["id"]: p["status"] for p in dbm.all_pages(self.db)}

    def test_renumbered_plan_moves_files(self):
        self._seed(OLD)
        s = self._replan(NEW)
        self.assertEqual(s["new"], ["2"])
        self.assertEqual(s["carried"], ["1"])
        self.assertEqual(len(s["moved"]), 3)
        self.assertEqual(s["removed"], [])
        st = self._status()
        self.assertEqual(st.pop("2"), "pending")
        self.assertTrue(all(v == "done" for v in st.values()), st)
        self.assertEqual((self.out / "3-Storage/3.1-Tuple-Codec.md")
                         .read_text(), "# Tuple Codec\n")
        self.assertEqual((self.out / "4-Recovery.md").read_text(),
                         "# Recovery\n")
        self.assertFalse((self.out / "2-Storage").exists())
        self.assertFalse((self.out / "2-Storage.md").exists())
        self.assertFalse((self.out / "3-Recovery.md").exists())
        # Recorded sources restored, not the new planner guess.
        self.assertIn("real.go", dbm.page_sources(self.db, "3.1"))
        self.assertNotIn("other.go", dbm.page_sources(self.db, "3.1"))
        self.assertEqual((self.out / "README.md").read_text(), "index\n")

    def test_link_rewrite(self):
        leaf = ("# Tuple Codec\n\n<details>\n- [x](../3-Recovery.md)\n"
                "</details>\n\nSee [rec](../3-Recovery.md#replay) and "
                "[parent](../2-Storage.md), [self](#top), "
                "[web](https://e.com/3-Recovery.md).\n"
                "```\n[code](../3-Recovery.md)\n```\n")
        top = ("# Recovery\n\nUses [codec](2-Storage/2.1-Tuple-Codec.md#enc"
               ") and [ov](1-Overview.md).\n")
        self._seed(OLD, {"2.1": leaf, "3": top})
        s = self._replan(NEW)
        got = (self.out / "3-Storage/3.1-Tuple-Codec.md").read_text()
        self.assertIn("[rec](../4-Recovery.md#replay)", got)
        self.assertIn("[parent](../3-Storage.md)", got)
        self.assertIn("[self](#top)", got)
        self.assertIn("(https://e.com/3-Recovery.md)", got)
        self.assertIn("<details>\n- [x](../3-Recovery.md)\n</details>", got)
        self.assertIn("```\n[code](../3-Recovery.md)\n```", got)
        got = (self.out / "4-Recovery.md").read_text()
        self.assertEqual(got, "# Recovery\n\nUses [codec]"
                         "(3-Storage/3.1-Tuple-Codec.md#enc) and "
                         "[ov](1-Overview.md).\n")
        self.assertEqual(s["relinked"], ["3.1", "4"])
        self.assertNotIn("1", s["relinked"])

    def test_reparented_page_not_matched(self):
        old = [P("1", "Overview", "1-Overview.md", kind="index"),
               P("2", "Recovery", "2-Recovery.md")]
        new = [P("1", "Overview", "1-Overview.md", kind="index"),
               P("2", "Core", "2-Core.md", kind="section"),
               P("2.1", "Recovery", "2-Core/2.1-Recovery.md", "2")]
        self._seed(old, {"2": "# Recovery\n\n[ov](1-Overview.md)\n"})
        s = self._replan(new)
        # Path keys differ (dir changed) and parents differ -> no match.
        self.assertIn("2-Recovery.md", s["removed"])
        self.assertEqual(s["new"], ["2", "2.1"])

    def test_removed_page_and_linkers(self):
        self._seed(OLD, {"1": "# Overview\n\n[r](3-Recovery.md)\n"})
        new = [p for p in OLD if p["id"] != "3"]
        s = self._replan(new)
        self.assertEqual(s["removed"], ["3-Recovery.md"])
        self.assertFalse((self.out / "3-Recovery.md").exists())
        self.assertEqual(s["stale_links"], ["1"])
        self.assertEqual(self._status()["1"], "pending")
        self.assertEqual(self._status()["2.1"], "done")

    def test_unplanned_files_untouched(self):
        self._seed(OLD)
        (self.out / "notes.md").write_text("mine\n")
        self._replan([p for p in OLD if p["id"] != "3"])
        self.assertTrue((self.out / "notes.md").exists())
        self.assertTrue((self.out / ".dwwm" / "wiki.db").exists())

    def test_title_fallback(self):
        self._seed(OLD)
        new = [P("1", "Overview", "1-Overview.md", kind="index"),
               P("2", "Storage", "2-Storage-Engine.md", kind="section"),
               P("2.1", "Tuple codec!", "2-Storage-Engine/2.1-Codec.md",
                 "2"),
               P("3", "Recovery", "3-Recovery.md")]
        s = self._replan(new)
        self.assertEqual(s["new"], [])
        self.assertEqual(s["removed"], [])
        self.assertTrue((self.out / "2-Storage-Engine/2.1-Codec.md")
                        .is_file())
        self.assertTrue(all(v == "done" for v in self._status().values()))

    def test_not_done_is_moved_but_pending(self):
        self._seed(OLD)
        self.db.execute("UPDATE pages SET status='failed' WHERE id='3'")
        s = self._replan(NEW)
        self.assertIn("4", s["regen"])
        self.assertEqual(self._status()["4"], "pending")
        self.assertTrue((self.out / "4-Recovery.md").is_file())

    def test_fresh_out_unchanged(self):
        s = self._replan(NEW)
        self.assertEqual(s["new"], [p["id"] for p in
                                    dbm.all_pages(self.db)])
        self.assertTrue(all(v == "pending" for v in self._status().values()))
        self.assertIn("p.go", dbm.page_sources(self.db, "2"))


class PlanIntegrationTest(unittest.TestCase):
    """planner.plan() shows the subagent the existing tree and carries
    over."""

    def test_plan_carries_over(self):
        import os
        import fake_responder as fr
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out"
            repo = Path(d) / "repo"
            repo.mkdir()
            db = dbm.open_db(out)
            env = {"DWWM_FAKE_PLAN_JSON": json.dumps({"pages": NEW})}
            prompt_log = out / ".dwwm" / "logs" / "plan-a1.prompt.md"
            with mock.patch.dict(os.environ, env), \
                    mock.patch("dwwm.gitutil.blob_base", return_value=None), \
                    mock.patch("dwwm.gitutil.head_sha", return_value=None):
                obj = fr.drive_call(planner.plan, out, repo, out, db)
                self.assertIn("(none — fresh wiki)",
                              prompt_log.read_text())
                self.assertEqual(len(obj["carryover"]["new"]), 5)
                db.execute("UPDATE pages SET status='done'")
                db.commit()
                for p in NEW:
                    f = out / p["file"]
                    f.parent.mkdir(parents=True, exist_ok=True)
                    f.write_text(f"# {p['title']}\n")
                obj = fr.drive_call(planner.plan, out, repo, out, db)
            self.assertIn("file `3-Storage/3.1-Tuple-Codec.md`",
                          prompt_log.read_text())
            self.assertEqual(len(obj["carryover"]["carried"]), 5)
            self.assertEqual(
                {r[0] for r in db.execute("SELECT status FROM pages")},
                {"done"})
            db.close()


if __name__ == "__main__":
    unittest.main()
