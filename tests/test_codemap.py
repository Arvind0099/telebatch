"""docs/CODEMAP.md lists every source file with its own description."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_codemap_is_current():
    done = subprocess.run([sys.executable, str(ROOT / "scripts" / "codemap.py"), "--check"],
                          capture_output=True, text=True, cwd=ROOT)
    assert done.returncode == 0, done.stderr + "Run: python scripts/codemap.py"


def test_every_file_says_what_it_is():
    text = (ROOT / "docs" / "CODEMAP.md").read_text(encoding="utf-8")
    assert "(no description" not in text, "give the file a docstring or first comment"
