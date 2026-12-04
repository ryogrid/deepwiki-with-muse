"""Mermaid diagram validation via a real headless parse.

Shells out to tools/mermaid-validator/validate.mjs (Puppeteer + mermaid.js,
same client-side parse GitHub performs). Structured results via --json.

The checker is optional: when node or the vendored node_modules are absent,
checks are skipped silently so the pipeline still works without Node.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent.parent / "tools" / "mermaid-validator"
SCRIPT = TOOLS_DIR / "validate.mjs"


def available() -> bool:
    """True when node + vendored deps (mermaid, puppeteer) are installed."""
    return (shutil.which("node") is not None
            and SCRIPT.is_file()
            and (TOOLS_DIR / "node_modules" / "mermaid").is_dir())


def check_files(paths: list[Path], timeout: int = 300) -> list[dict]:
    """Return [{'file': str, 'line': int, 'error': str}] for broken diagrams."""
    if not paths or not available():
        return []
    argv = ["node", str(SCRIPT), "--json", *[str(p) for p in paths]]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return []
    try:
        report = json.loads(proc.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        return [{"file": "", "line": 0,
                 "error": f"mermaid-validator crashed: {proc.stderr[:200]}"}]
    return report.get("errors", [])
