import subprocess
import tempfile
import unittest
from pathlib import Path

from dwwm import gitutil


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c",
         "user.name=t", *args],
        capture_output=True, text=True)


class GitUtilTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.repo = Path(self.dir.name)
        git(self.repo, "init", "-q")
        (self.repo / "a.txt").write_text("one\n")
        (self.repo / "gone.txt").write_text("x\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")

    def tearDown(self):
        self.dir.cleanup()

    def test_head_sha(self):
        sha = gitutil.head_sha(self.repo)
        self.assertIsNotNone(sha)
        self.assertEqual(len(sha), 40)

    def test_head_sha_not_repo(self):
        self.assertIsNone(gitutil.head_sha("/nonexistent-path-xyz"))

    def test_changed_files(self):
        old = gitutil.head_sha(self.repo)
        (self.repo / "a.txt").write_text("two\n")
        (self.repo / "b.txt").write_text("new\n")
        (self.repo / "gone.txt").unlink()
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "c2")
        sha2 = gitutil.head_sha(self.repo)
        diff = gitutil.changed_files(self.repo, old)
        self.assertIn("a.txt", diff["modified"])
        self.assertIn("b.txt", diff["added"])
        self.assertIn("gone.txt", diff["deleted"])
        self.assertTrue(gitutil.is_ancestor(self.repo, old))
        self.assertTrue(gitutil.is_ancestor(self.repo, sha2))

    def test_changed_files_bad_sha(self):
        self.assertIsNone(gitutil.changed_files(self.repo, "0" * 40))

    def test_blob_base_https(self):
        git(self.repo, "remote", "add", "origin",
            "https://github.com/foo/bar.git")
        base = gitutil.blob_base(self.repo, "abc123")
        self.assertEqual(base, "https://github.com/foo/bar/blob/abc123")

    def test_blob_base_ssh(self):
        git(self.repo, "remote", "add", "origin", "git@github.com:foo/bar.git")
        self.assertIn("github.com/foo/bar/blob/", gitutil.blob_base(self.repo))

    def test_blob_base_no_remote(self):
        self.assertIsNone(gitutil.blob_base(self.repo))

    def test_worktree_roundtrip(self):
        sha = gitutil.head_sha(self.repo)
        wt = Path(self.dir.name) / "wt"
        self.assertTrue(gitutil.add_worktree(self.repo, wt, sha))
        # Pinned snapshot: detached at sha, files checked out.
        self.assertEqual(gitutil.head_sha(wt), sha)
        self.assertTrue((wt / "a.txt").is_file())
        gitutil.remove_worktree(self.repo, wt)
        self.assertFalse(wt.exists())
        r = subprocess.run(["git", "-C", str(self.repo), "worktree",
                            "list", "--porcelain"], capture_output=True,
                           text=True)
        self.assertNotIn(str(wt), r.stdout)

    def test_worktree_pins_old_commit(self):
        old = gitutil.head_sha(self.repo)
        (self.repo / "a.txt").write_text("two\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "c2")
        wt = Path(self.dir.name) / "wt"
        self.assertTrue(gitutil.add_worktree(self.repo, wt, old))
        self.assertEqual((wt / "a.txt").read_text(), "one\n")
        gitutil.remove_worktree(self.repo, wt)

    def test_add_worktree_bad_sha(self):
        wt = Path(self.dir.name) / "wt"
        self.assertFalse(gitutil.add_worktree(self.repo, wt, "0" * 40))


if __name__ == "__main__":
    unittest.main()
