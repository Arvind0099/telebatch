"""Reads batch files. Pure functions: text in, items and problems out.

TXT     Title: https://link          one per line; the LAST "http" in the
        https://link                  line starts the link, so titles may
        # comment                     contain colons
JSON    [{"title": "...", "url": "..."}]   or   {"Title": "https://link"}
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

from telebatch.core.models import Item
from telebatch.core.variables import PLACEHOLDER as _PLACEHOLDER
from telebatch.utils.text import clip

_LINK = re.compile(r"https?://\S+", re.I)


def tighten_placeholders(line: str) -> str:
    """"{{ NAME }}" → "{{NAME}}": the space would end the link."""
    return _PLACEHOLDER.sub(r"{{\1}}", line) if "{{" in line else line


@dataclass
class ParsedBatch:
    items: list[Item] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    duplicates: int = 0


def title_from_url(url: str) -> str:
    parts = urlsplit(url)
    path = _PLACEHOLDER.sub("", parts.path)  # a {{NAME}} is no title
    last = unquote(re.sub(r"/+", "/", path).rstrip("/").rsplit("/", 1)[-1])
    return clip(re.sub(r"\.[a-z0-9]{2,5}$", "", last, flags=re.I) or parts.hostname or "file", 150)


def parse_batch(data: bytes | str, filename: str = "", limit: int = 5000) -> ParsedBatch:
    text = data.decode("utf-8-sig", "replace") if isinstance(data, bytes) else data
    result = ParsedBatch()
    seen: set[str] = set()

    def add(title: str, url: str, where: str) -> None:
        url = tighten_placeholders(url.strip().strip("<>\"'"))
        try:
            valid = urlsplit(url).scheme in ("http", "https") and bool(urlsplit(url).hostname)
        except ValueError:
            valid = False
        if not valid:
            result.problems.append(f"{where}: not a valid link")
        elif url in seen:
            result.duplicates += 1
        elif len(result.items) >= limit:
            if len(result.items) == limit and not any("limit" in p for p in result.problems):
                result.problems.append(f"only the first {limit} links are used (limit)")
        else:
            seen.add(url)
            clean = re.sub(r"\s+", " ", title or "").strip(" :-\t") or title_from_url(url)
            result.items.append(Item(len(result.items) + 1, clip(clean, 200), url))

    if filename.lower().endswith(".json") or text.lstrip()[:1] in ("[", "{"):
        try:
            _read_json(json.loads(text), add, result)
            return result
        except ValueError as e:
            if filename.lower().endswith(".json"):
                result.problems.append(f"not valid JSON: {e}")
                return result
    for number, raw in enumerate(text.splitlines(), start=1):
        line = tighten_placeholders(raw.strip())
        if not line or line.startswith("#"):
            continue
        links = list(_LINK.finditer(line))
        if not links:
            result.problems.append(f"line {number}: no link in “{clip(line, 60)}”")
            continue
        # A link may itself carry a link (…?url=https://…): take the first
        # one that is preceded by the title, i.e. the first in the line.
        match = links[0]
        add(line[: match.start()], match.group(), f"line {number}")
    return result


def _read_json(data, add, result: ParsedBatch) -> None:
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        data = data["items"]
    if isinstance(data, dict):
        for title, value in data.items():
            url = value.get("url") if isinstance(value, dict) else value
            if isinstance(url, list):
                url = url[0] if url else ""
            add(str(title), str(url or ""), f"“{clip(str(title), 40)}”")
    elif isinstance(data, list):
        for number, entry in enumerate(data, start=1):
            if isinstance(entry, str):
                add("", entry, f"entry {number}")
            elif isinstance(entry, dict):
                add(str(entry.get("title") or entry.get("name") or ""),
                    str(entry.get("url") or entry.get("link") or ""), f"entry {number}")
            else:
                result.problems.append(f"entry {number}: expected an object or a link")
    else:
        result.problems.append("expected a list or an object")


def batch_name(filename: str) -> str:
    name = re.sub(r"\.(txt|json)$", "", (filename or "").strip(), flags=re.I)
    return clip(re.sub(r"\s+", " ", name).strip(), 120) or "Untitled batch"


def dump_batch(rows: list[tuple[str, str]]) -> str:
    """The reverse: (title, url) rows as a TXT batch file."""
    return "\n".join(f"{re.sub(r'https?://', '', title).strip() or 'file'}: {url}" for title, url in rows) + "\n"
