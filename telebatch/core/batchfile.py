"""Reads batch files. Pure functions: text in, items and problems out.

TXT     Title: https://link          one per line; the FIRST link in the line
        https://link                  is the link, the text before it the
        # comment                     title (so titles may contain colons)
        [[Batch name]]                every line below goes into that batch
        [[Other]] Title: https://…    this one line only
JSON    [{"title": "...", "url": "...", "batch": "..."}]
        {"Title": "https://link", "Batch": {"Title": "https://link"}}

One file may hold several batches. Each is numbered from 1. The same file
twice in one batch is kept once (the first wins); the same file in two
batches stays in both and is downloaded once (the scheduler sees to that).
`THUMBNAIL:` lines, written by some link extractors, are skipped.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

from telebatch.core.models import Item
from telebatch.core.variables import PLACEHOLDER as _PLACEHOLDER
from telebatch.utils.masking import HIDDEN, mask
from telebatch.utils.text import clip

_LINK = re.compile(r"https?://\S+", re.I)
_HEADER = re.compile(r"^\[\[(.*?)\]\]\s*(.*)$")
_LINES = re.compile(r"\r\n|\r|\n")
_KEYLIKE = re.compile(r"[A-Za-z0-9+/=_-]{120,}")  # a key or token pasted into a line
NAME_LIMIT = 120
UNTITLED = "Untitled batch"


class Problem(str):
    """A line that was left out. Reads as "line 4: no link" (so it can be
    shown like any text) and keeps its parts: `line` (0 = the whole file),
    `text` (the line, masked and clipped) and `reason`."""

    line: int
    text: str
    reason: str
    unit: str  # "line" (TXT) or "entry" (JSON)

    def __new__(cls, line: int, text: str, reason: str, unit: str = "line") -> Problem:
        self = super().__new__(cls, f"{unit} {line}: {reason}" if line else reason)
        self.line, self.text, self.reason, self.unit = line, _shown(text), reason, unit
        return self

    def where(self) -> str:
        """"Line 4", "Entry 2", or "File" for the whole file."""
        return f"{self.unit.capitalize()} {self.line}" if self.line else "File"


def _shown(text: str) -> str:
    """A bad line as it may be shown: masked, no long key-like runs, short."""
    return clip(_KEYLIKE.sub(HIDDEN, mask(str(text or ""))), 300)


def tighten_placeholders(line: str) -> str:
    """"{{ NAME }}" → "{{NAME}}": the space would end the link."""
    return _PLACEHOLDER.sub(r"{{\1}}", line) if "{{" in line else line


@dataclass
class ParsedBatch:
    items: list[Item] = field(default_factory=list)  # every batch, in file order
    problems: list[Problem] = field(default_factory=list)
    duplicates: int = 0   # left out: the same file twice in one batch
    shared: int = 0       # items whose file is in an earlier batch of this file as well
    format: str = "txt"   # "txt" or "json": problems count lines or entries
    error: str = ""       # the file as a whole can't be read (a .json file that is no JSON)

    @property
    def unique(self) -> int:
        """Files to fetch: every link once, however many batches list it."""
        return len(self.items) - self.shared

    def groups(self) -> list[tuple[str, list[Item]]]:
        """(batch name, its items) in the order the batches first appear.
        A header with nothing under it makes no batch."""
        found: dict[str, tuple[str, list[Item]]] = {}
        for item in self.items:
            found.setdefault(item.batch.casefold(), (item.batch, []))[1].append(item)
        return list(found.values())


def title_from_url(url: str) -> str:
    parts = urlsplit(url)
    path = _PLACEHOLDER.sub("", parts.path)  # a {{NAME}} is no title
    last = unquote(re.sub(r"/+", "/", path).rstrip("/").rsplit("/", 1)[-1])
    return clip(re.sub(r"\.[a-z0-9]{2,5}$", "", last, flags=re.I) or parts.hostname or "file", 150)


def clean_name(name: str) -> str:
    """A batch name as stored: one line, single spaces, at most 120 characters."""
    return clip(re.sub(r"\s+", " ", str(name or "")).strip(), NAME_LIMIT)


def looks_like_json(text: str, kind: str = "", filename: str = "") -> bool:
    if kind == "json" or filename.lower().endswith(".json"):
        return True
    start = text.lstrip()[:2]
    return start[:1] == "{" or (start[:1] == "[" and start != "[[")


def parse_batch(data: bytes | str, filename: str = "", limit: int = 5000, default: str = "",
                key: Callable[[str], str] | None = None, kind: str = "") -> ParsedBatch:
    """`default` names the batch of lines without a [[batch]] of their own.
    `key` tells which links are the same file (default: the same text);
    pass the sources' file id. `kind="json"` (or a .json file name) insists
    on JSON; otherwise JSON is tried when the text looks like it."""
    text = data.decode("utf-8-sig", "replace") if isinstance(data, bytes) else data.removeprefix("\ufeff")
    result = ParsedBatch()
    home = clean_name(default) or UNTITLED
    batches: dict[str, dict] = {}       # casefold(name) → {"name", "count", "seen"}
    everywhere: set[str] = set()        # keys of every accepted item
    full = False

    def identity(url: str) -> str:
        try:
            return (key(url) if key else url) or url
        except Exception:  # a source's file_id must not break reading the file
            return url

    def add(batch: str, title: str, url: str, line: int, raw: str) -> None:
        nonlocal full
        url = tighten_placeholders(url.strip().strip("<>\"'"))
        try:
            valid = urlsplit(url).scheme.lower() in ("http", "https") and bool(urlsplit(url).hostname)
        except ValueError:
            valid = False
        if not valid:
            result.problems.append(Problem(line, raw, "not a valid link", unit))
            return
        # The first spelling of a name wins: [[polity]] joins [[Polity]],
        # as the database (COLLATE NOCASE) would anyway.
        state = batches.setdefault(batch.casefold(), {"name": batch, "count": 0, "seen": set()})
        file_key = identity(url)
        if file_key in state["seen"]:
            result.duplicates += 1
            return
        if len(result.items) >= limit:
            if not full:
                full = True
                result.problems.append(Problem(0, "", f"only the first {limit} links are used (limit)"))
            return
        state["seen"].add(file_key)
        state["count"] += 1
        if file_key in everywhere:
            result.shared += 1
        everywhere.add(file_key)
        clean = re.sub(r"\s+", " ", title or "").strip(" :-\t") or title_from_url(url)
        result.items.append(Item(state["count"], clip(clean, 200), url, state["name"]))

    unit = "line"
    if looks_like_json(text, kind, filename):
        try:
            parsed = json.loads(text)
        except ValueError as e:
            if kind == "json" or filename.lower().endswith(".json"):
                result.error = f"This is not valid JSON ({e})."
                result.problems.append(Problem(0, "", result.error))
                return result
        else:
            result.format, unit = "json", "entry"
            _read_json(parsed, home, add, result)
            return result

    current = home
    for number, raw in enumerate(_LINES.split(text), start=1):  # numbers as an editor shows them
        line = tighten_placeholders(raw.strip())
        if not line or line.startswith("#") or line[:10].lower() == "thumbnail:":
            continue
        batch = current
        header = _HEADER.match(line)
        if header:
            name, rest = clean_name(header.group(1)), header.group(2).strip()
            if not name:
                result.problems.append(Problem(number, line, "empty batch name in [[ ]]"))
                continue
            if not rest or rest.startswith("#"):
                current = name  # sticky: the lines below belong to it
                continue
            if rest[:10].lower() == "thumbnail:":
                continue
            batch, line = name, rest  # this line only
        links = list(_LINK.finditer(line))
        if not links:
            result.problems.append(Problem(number, raw.strip(), "no link"))
            continue
        # A link may itself carry a link (…?url=https://…): take the first
        # one, the one the title is written in front of.
        match = links[0]
        add(batch, line[: match.start()], match.group(), number, raw.strip())
    return result


def _read_json(data, home: str, add, result: ParsedBatch) -> None:
    entry = 0

    def one(batch: str, title: str, value) -> bool:
        """An item if `value` is a link, a list starting with a link, or an
        object with a "url"/"link". Anything else: False."""
        nonlocal entry
        url = value
        if _link_list(value):
            return False  # ["https://…", "https://…"]: a batch of links
        if isinstance(value, list) and value and isinstance(value[0], str):
            url = value[0]  # the rest is ignored
        elif isinstance(value, dict) and isinstance(value.get("url") or value.get("link"), str):
            url = value.get("url") or value.get("link")
        if not isinstance(url, str):
            return False
        entry += 1
        add(batch, title, url, entry, f"{title}: {url}")
        return True

    def bad(title: str, value, reason: str) -> None:
        nonlocal entry
        entry += 1
        shown = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)[:300]
        result.problems.append(Problem(entry, f"{title}: {shown}", reason, "entry"))

    def listed(batch: str, entries: list) -> None:
        for value in entries:
            if isinstance(value, str):
                one(batch, "", value)
            elif isinstance(value, dict):
                title = str(value.get("title") or value.get("name") or "")
                named = value.get("batch")
                target = (clean_name(named) or batch) if isinstance(named, str) else batch
                if not one(target, title, value):
                    bad(title, value, "no link")
            else:
                bad("", value, "expected an object or a link")

    if isinstance(data, dict) and isinstance(data.get("items"), list):
        named = data.get("name")
        listed((clean_name(named) or home) if isinstance(named, str) else home, data["items"])
    elif isinstance(data, dict):
        for title, value in data.items():
            title = str(title)
            if one(home, title, value):
                continue
            if isinstance(value, list) and value:  # {"Batch": [{"title", "url"}, …]}
                name = clean_name(title)
                if name:
                    listed(name, value)
                else:
                    for inner in value:
                        bad(title, inner, "empty batch name")
            elif isinstance(value, dict):  # {"Batch": {"Title": link, …}}
                name = clean_name(title)
                for inner_title, inner in value.items():
                    inner_title = str(inner_title)
                    if not name:
                        bad(inner_title, inner, "empty batch name")
                    elif not one(name, inner_title, inner):
                        nested = (isinstance(inner, dict) and inner) or _link_list(inner)
                        bad(inner_title, inner, "batches can't be nested" if nested else "no link")
            else:
                bad(title, value, "no link")
    elif isinstance(data, list):
        listed(home, data)
    else:
        result.problems.append(Problem(0, "", "expected a list or an object"))


def _link_list(value) -> bool:
    """Two or more links and nothing else (a list starting with a link
    and holding anything else is one file: its first entry)."""
    return (isinstance(value, list) and len(value) > 1
            and all(isinstance(v, str) and _LINK.match(v.strip()) for v in value))


def batch_name(filename: str) -> str:
    name = re.sub(r"\.(txt|json)$", "", (filename or "").strip(), flags=re.I)
    return clean_name(name) or UNTITLED


def batch_line(title: str, url: str) -> str:
    """One TXT line that reads back as exactly this title and link."""
    title = " ".join(re.sub(r"https?://", "", title or "", flags=re.I).split()).lstrip("#").strip()
    if title.startswith("[["):
        title = "[ [" + title[2:]
    if title[:10].lower() == "thumbnail:":
        title = "Thumbnail -" + title[10:]
    return f"{title or 'file'}: {url}"


def header_line(name: str) -> str:
    """A [[name]] line that reads back as this name: the first "]]" ends a
    name, so one inside it (or a "]" at its end) gets a space."""
    text = clean_name(name) or UNTITLED
    while "]]" in text:
        text = text.replace("]]", "] ]")
    return f"[[{text} ]]" if text.endswith("]") else f"[[{text}]]"


def dump_batch(rows: list[tuple[str, str]] | list[tuple[str, str, str]]) -> str:
    """The reverse: (title, url) rows as a TXT batch file. Rows of (title,
    url, batch) from more than one batch get [[batch]] headers."""
    names = list(dict.fromkeys(row[2] for row in rows if len(row) > 2))
    if len(names) < 2:
        return "\n".join(batch_line(row[0], row[1]) for row in rows) + "\n"
    out: list[str] = []
    for name in names:
        out += ["", header_line(name)] if out else [header_line(name)]
        out += [batch_line(row[0], row[1]) for row in rows if len(row) > 2 and row[2] == name]
    return "\n".join(out) + "\n"
