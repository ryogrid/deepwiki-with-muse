import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dwwm import mermaid


class MermaidWrapper(unittest.TestCase):

    def test_empty_paths_returns_empty(self):
        self.assertEqual(mermaid.check_files([]), [])

    def test_unavailable_returns_empty(self):
        with mock.patch.object(mermaid, "available", return_value=False):
            with tempfile.TemporaryDirectory() as td:
                f = Path(td) / "p.md"
                f.write_text("# T\n\n```mermaid\ngraph TD\n  A-->B\n```\n")
                self.assertEqual(mermaid.check_files([f]), [])

    @unittest.skipUnless(mermaid.available(),
                         "node validator deps not installed")
    def test_valid_block_passes(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "ok.md"
            f.write_text("# T\n\n```mermaid\nsequenceDiagram\n"
                         "    A->>B: hello\n```\n")
            self.assertEqual(mermaid.check_files([f]), [])

    @unittest.skipUnless(mermaid.available(),
                         "node validator deps not installed")
    def test_invalid_block_reports_file_line_and_error(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "bad.md"
            f.write_text("# T\n\n```mermaid\nsequenceDiagram\n"
                         "    A->>B: foo; bar\n```\n")
            errors = mermaid.check_files([f])
            self.assertEqual(len(errors), 1)
            self.assertEqual(Path(errors[0]["file"]), f)
            self.assertEqual(errors[0]["line"], 3)
            self.assertTrue(errors[0]["error"])


    def test_cli_missing_path_is_usage_error(self):
        from dwwm.cli import main
        with mock.patch.object(mermaid, "available", return_value=True):
            self.assertEqual(main(["mermaid-check", "/no/such/path"]), 2)

    @unittest.skipUnless(mermaid.available(),
                         "node validator deps not installed")
    def test_cli_reports_errors_and_exit_code(self):
        from dwwm.cli import main
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "bad.md"
            f.write_text("# T\n\n```mermaid\nsequenceDiagram\n"
                         "    A->>B: foo; bar\n```\n")
            self.assertEqual(main(["mermaid-check", str(f)]), 1)
            f.write_text("# T\n\n```mermaid\nsequenceDiagram\n"
                         "    A->>B: hello\n```\n")
            self.assertEqual(main(["mermaid-check", str(f)]), 0)


if __name__ == "__main__":
    unittest.main()
