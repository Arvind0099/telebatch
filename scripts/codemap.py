"""Write docs/CODEMAP.md: one line per source file, from its own docstring or first comment.

An assistant (or a person) reads this map instead of opening twenty files to find the
two that matter. The line counts are rounded and only a hint; `--check` ignores them, so
the map goes stale only when a file is added, removed, renamed or re-described.

    python scripts/codemap.py           # rewrite docs/CODEMAP.md
    python scripts/codemap.py --check   # exit 1 if it is out of date (CI, tests)
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "CODEMAP.md"

# What gets mapped, in this order. Tests, docs and images are left out on purpose:
# an assistant should not read them to find code.
GROUPS = (
    ("telebatch", "The bot", ("*.py",)),
    ("telebatch/web", "Dashboard pages and assets", ("*.html", "static/*.css", "static/js/*.js")),
    ("plugins", "Your own sources", ("*.py",)),
    ("scripts", "Maintenance scripts", ("*.py",)),
    ("deploy", "Deploy scripts", ("**/*.sh", "**/*.ps1", "**/*.bat", "**/*.service", "caddy/Caddyfile")),
)
HEADER = """# Code map

One line per source file, written by `python scripts/codemap.py` from each file's own
docstring or first comment: change the docstring, not this file. Line counts are
rounded. Start with [AGENTS.md](../AGENTS.md) for the rules and which files belong to
which kind of change.
"""


def _first_sentence(text: str) -> str:
    """The first sentence of the first paragraph; a colon at a line end ends it too."""
    paragraph = re.split(r"\n\s*\n", text.strip(), maxsplit=1)[0]
    match = re.match(r"(.+?)(?:[.!?](?=\s|$)|:\s*\n)", paragraph, re.S)
    line = " ".join((match.group(1) if match else paragraph).split()).rstrip(" :")
    if line and line[-1] not in ".!?…)":
        line += "."
    return line if len(line) <= 160 else line[:157].rstrip() + "…"


def describe(path: Path) -> str:
    """The first sentence of a file's docstring or leading comment, or ''."""
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""
    if path.suffix == ".py":
        try:
            doc = ast.get_docstring(ast.parse(source))
        except SyntaxError:
            doc = None
        if doc:
            return _first_sentence(doc)
    if path.suffix in (".js", ".css"):
        match = re.match(r"\s*/\*+(.*?)\*/", source, re.S)
        if match:
            return _first_sentence(re.sub(r"[─—-]{2,}", " ", match.group(1)).strip(" *"))
        match = re.match(r"\s*//\s*(.+)", source)
        if match:
            return _first_sentence(match.group(1))
    if path.suffix == ".html":
        match = re.search(r"<!--(.*?)-->", source, re.S)
        if match:
            return _first_sentence(match.group(1))
        match = re.search(r"<title>(.*?)</title>", source, re.S)
        if match:
            return _first_sentence(match.group(1))
    # shell, PowerShell, batch, systemd, Caddy: the first comment lines after a shebang
    lines = []
    for raw in source.splitlines():
        line = raw.strip()
        if line.startswith("#!") or line.lower() == "@echo off" or (not lines and not line):
            continue
        for mark in ("#", "::", "REM ", "rem "):
            if line.startswith(mark):
                lines.append(line[len(mark):].strip())
                break
        else:
            break
    if path.suffix == ".ps1" and not lines:
        match = re.search(r"\.SYNOPSIS\s*(.+?)\n\s*\n", source, re.S)
        if match:
            return _first_sentence(match.group(1))
    return _first_sentence(" ".join(lines)) if lines else ""


def _size(path: Path) -> str:
    count = sum(1 for _ in path.open(encoding="utf-8", errors="replace"))
    if count < 50:
        return f"{count} lines"
    return f"~{round(count / 50) * 50} lines"


def _files(base: Path, patterns: tuple[str, ...], seen: set[Path]) -> list[Path]:
    found = []
    for pattern in patterns:
        for path in sorted(base.glob(pattern)):
            if path.is_file() and path not in seen and "__pycache__" not in path.parts:
                seen.add(path)
                found.append(path)
    return found


def build() -> str:
    out = [HEADER]
    seen: set[Path] = set()
    for folder, title, patterns in GROUPS:
        base = ROOT / folder
        if not base.is_dir():
            continue
        if folder == "telebatch":  # every package, folder by folder; the web assets get their own group
            files = sorted((p for p in base.rglob("*.py") if "__pycache__" not in p.parts),
                           key=lambda p: (p.parent.relative_to(base).parts, p.name))
            seen.update(files)
            files = [p for p in files if p.stat().st_size]  # empty __init__.py files say nothing
        else:
            files = _files(base, patterns, seen)
        if not files:
            continue
        out.append(f"\n## {title}\n")
        current = None
        for path in files:
            rel = path.relative_to(ROOT).as_posix()
            parent = path.parent.relative_to(ROOT).as_posix()
            if folder == "telebatch" and parent != current:
                current = parent
                out.append(f"\n**`{parent}/`**\n")
            text = describe(path) or "(no description: add a docstring)"
            out.append(f"- [`{rel}`](../{rel}) · {_size(path)} · {text}")
    return "\n".join(out).rstrip() + "\n"


def _comparable(text: str) -> str:
    return re.sub(r" · (~?\d+) lines · ", " · ", text.replace("\r\n", "\n"))


def main(argv: list[str]) -> int:
    text = build()
    if "--check" in argv:
        current = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
        if _comparable(current) != _comparable(text):
            print("docs/CODEMAP.md is out of date: run python scripts/codemap.py", file=sys.stderr)
            return 1
        return 0
    OUT.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {OUT.relative_to(ROOT).as_posix()}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
