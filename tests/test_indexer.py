import subprocess
import tempfile
import unittest
from pathlib import Path

from dwwm import db as dbm, indexer


class GoImportParseTest(unittest.TestCase):
    def test_block_and_single(self):
        src = '''
package main

import "fmt"
import alias "example.com/x/pkg/b"

import (
    "os"
    _ "example.com/x/pkg/c"
    . "example.com/x/pkg/d"
    "example.com/x/pkg/b"  // dup
)
'''
        imports = indexer.go_imports(src)
        self.assertEqual(imports, [
            "fmt", "example.com/x/pkg/b", "os",
            "example.com/x/pkg/c", "example.com/x/pkg/d"])


class ScanTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.repo = Path(self.dir.name)
        (self.repo / "go.mod").write_text("module example.com/x\n\ngo 1.22\n")
        (self.repo / "main.go").write_text(
            'package main\nimport (\n\t"fmt"\n\t"example.com/x/pkg/b"\n)\n'
            'func main() { b.Hi(); fmt.Println() }\n')
        (self.repo / "util.go").write_text("package main\nfunc u() {}\n")
        pkg = self.repo / "pkg" / "b"
        pkg.mkdir(parents=True)
        (pkg / "b.go").write_text("package b\nfunc Hi() {}\n")
        (pkg / "b2.go").write_text("package b\nfunc Hi2() {}\n")
        (self.repo / "node_modules").mkdir()
        (self.repo / "node_modules" / "junk.js").write_text("x=1\n")
        subprocess.run(["git", "-C", str(self.repo), "init", "-q"],
                       capture_output=True)
        self.out = Path(self.dir.name) / "out"
        self.db = dbm.open_db(self.out)

    def tearDown(self):
        self.db.close()
        self.dir.cleanup()

    def test_scan_files(self):
        res = indexer.scan(self.repo, self.db)
        self.assertEqual(res["files"], 5)  # go.mod + 3 .go + junk excluded
        rows = {r[0] for r in self.db.execute("SELECT path FROM files")}
        self.assertEqual(rows, {"go.mod", "main.go", "util.go",
                                "pkg/b/b.go", "pkg/b/b2.go"})

    def test_go_deps(self):
        indexer.scan(self.repo, self.db)
        edges = set(self.db.execute("SELECT src,dst FROM deps"))
        # main.go imports pkg/b -> edges to both files in the package.
        self.assertIn(("main.go", "pkg/b/b.go"), edges)
        self.assertIn(("main.go", "pkg/b/b2.go"), edges)

    def test_reverse_deps(self):
        indexer.scan(self.repo, self.db)
        rd = indexer.reverse_deps(self.db, {"pkg/b/b.go"}, depth=1)
        self.assertIn("main.go", rd)
        self.assertNotIn("pkg/b/b2.go", rd)  # same package: no edge to itself

    def test_prune_deleted(self):
        indexer.scan(self.repo, self.db)
        (self.repo / "util.go").unlink()
        indexer.scan(self.repo, self.db)
        rows = {r[0] for r in self.db.execute("SELECT path FROM files")}
        self.assertNotIn("util.go", rows)

    def test_go_test_files_excluded(self):
        self.assertTrue(indexer.is_test_file("pkg/a/a_test.go"))
        self.assertFalse(indexer.is_test_file("pkg/a/attest.go"))
        self.assertTrue(indexer.is_excluded(Path("x_test.go"), None, set()))

    def test_out_dir_excluded(self):
        (self.out).mkdir(exist_ok=True)
        # put out dir inside repo
        inside = self.repo / "wiki"
        inside.mkdir()
        (inside / "page.md").write_text("# x\n")
        indexer.scan(self.repo, self.db, out_dir=inside)
        rows = {r[0] for r in self.db.execute("SELECT path FROM files")}
        self.assertNotIn("wiki/page.md", rows)


if __name__ == "__main__":
    unittest.main()
