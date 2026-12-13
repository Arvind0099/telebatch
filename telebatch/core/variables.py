"""Variables: named values (tokens, keys) saved once and used by name.

An entry is used in one of three ways:

    code     a plugin reads it with ctx.var("NAME"); never put into a link or header
    link     https://site.com/v.m3u8?t={{NAME}} in a batch, filled in at download time
    header   sent automatically as a request header to the entry's domains

Shared entries are the owner's and every batch may use them; a user's personal
entries replace shared ones of the same name, for that user's batches only.

What keeps the values safe:

* Links and headers get a value only for the DOMAINS listed with it. Batch
  files come from other people; without this a line pointing at their own
  server would receive the token. The host is taken strictly and before
  anything is filled in (no user:pass@, no backslashes, no IP addresses).
* A link keeps its {{NAME}} everywhere it is stored or shown (queue, failures,
  library, exports). It is filled in only for the download itself
  (FetchContext.url), so a changed token never changes a file's identity.
* Values can be written, never read back: describe() is all panels get, and
  pointing a saved value at other domains or another header needs the value
  again.
* redact() removes every value (and its URL-encoded forms) from anything
  logged or shown: it is a redactor of the shared masker (utils/masking.py).

Stored in kv rows under "secret:" (kept out of backups, synced to MongoDB):
"secret:vars" holds the shared entries, "secret:vars:<user id>" a user's own.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any
from urllib.parse import quote, quote_plus, urlsplit

from telebatch.db.store import StoreError

LOG = logging.getLogger("telebatch.variables")

NAME = re.compile(r"[A-Z][A-Z0-9_]{1,39}")
PLACEHOLDER = re.compile(r"\{\{\s*([A-Z][A-Z0-9_]{1,39})\s*\}\}")
HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")
HEADER = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,59}")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_AUTHORITY = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^/?#]*")
# Set by the download tools themselves, or meaningless per request. Cookies have
# their own place: the owner's cookie file (/cookies).
FORBIDDEN_HEADERS = frozenset(("host", "content-length", "transfer-encoding", "connection", "range", "te",
                               "upgrade", "cookie", "set-cookie"))

SHARED = 0                      # the scope of the shared entries; any other number is a user id
SHARED_KEY = "secret:vars"
MAX_SHARED, MAX_PERSONAL, MAX_HOSTS = 100, 20, 10
MAX_VALUE, MAX_NOTE = 4096, 120
MIN_REDACT = 6                  # shorter values would blank out innocent text
KEEP_RETIRED = 100              # replaced or deleted values still redacted until the restart


class VarError(StoreError):
    """The input makes no sense; the message is fit for people and never
    contains a value."""


class VarExists(VarError):
    """`new` was asked for, but the name is taken."""


class NotSaved(StoreError):
    """The database could not be written or read: nothing was changed."""


@dataclass(frozen=True)
class VarSpec:
    """A variable a plugin reads with ctx.var(name). Code-only: never filled
    into a link or sent as a header. `clean(raw) -> value` may tidy what was
    typed or raise ValueError (its message must not contain the value).
    secret=False: shown in full on the panels and not redacted (for a value
    like a public page address)."""
    name: str
    label: str = ""
    help: str = ""
    secret: bool = True
    clean: Callable[[str], str] | None = None


# ── cleaning what people type ───────────────────────────────────────
def clean_name(raw: Any) -> str:
    text = str(raw or "").strip() if isinstance(raw, str) else ""
    name = re.sub(r"[\s\-]+", "_", text).upper() if text.isascii() else ""
    if not NAME.fullmatch(name):
        raise VarError("Name: 2 to 40 letters, digits or _ and a letter first (for example SITE_TOKEN).")
    return name


def clean_hosts(raw: Any) -> list[str]:
    if raw is None:
        return []
    items = raw if isinstance(raw, (list, tuple)) else re.split(r"[\s,]+", str(raw).strip())
    hosts: list[str] = []
    for item in items:
        item = str(item).strip().lower()
        if not item or item == "-":
            continue
        if "://" in item:
            try:
                item = urlsplit(item).hostname or ""
            except ValueError:
                item = ""
        item = item.split("/", 1)[0].removeprefix("*.").strip(".")
        if not HOST.fullmatch(item):
            raise VarError(f"Domain: '{item[:60]}' is not a domain (write it like site.com).")
        if item not in hosts:
            hosts.append(item)
    if len(hosts) > MAX_HOSTS:
        raise VarError(f"Domain: at most {MAX_HOSTS}.")
    return hosts


def clean_header(raw: Any) -> str:
    header = str(raw or "").strip().rstrip(":").strip()
    if not header or header == "-":
        return ""
    if not HEADER.fullmatch(header):
        raise VarError("Header: only a header name, like Authorization or x-auth-token.")
    if header.lower() in ("cookie", "set-cookie"):
        raise VarError("Header: cookies are not sent this way; the owner's /cookies file is for sign-ins.")
    if header.lower() in FORBIDDEN_HEADERS:
        raise VarError(f"Header: {header} is set by the download tool itself.")
    return header


def clean_value(raw: Any, header: str = "") -> str:
    if not isinstance(raw, str):
        raise VarError("Value: text is needed.")
    value = raw.strip()
    if not value:
        raise VarError("Value: it is empty.")
    if len(value) > MAX_VALUE:
        raise VarError(f"Value: at most {MAX_VALUE} characters.")
    # It ends up in links, header lines and quoted config-file arguments: no
    # quoting tricks and no line breaks (so no header injection either).
    if '"' in value or "\\" in value or CONTROL.search(value):
        raise VarError('Value: the characters " and \\ and line breaks are not allowed.')
    if "{{" in value or "}}" in value:
        raise VarError("Value: {{ and }} are not allowed.")
    if header and not value.isascii():
        raise VarError("Value: a header can only hold plain (ASCII) characters.")
    return value


def clean_note(raw: Any) -> str:
    return CONTROL.sub(" ", str(raw or "")).strip()[:MAX_NOTE]


# ── links ───────────────────────────────────────────────────────────
def link_host(link: Any) -> str | None:
    """The host a download would contact for this link, or None when that is
    not beyond doubt (user:pass@, backslashes, control characters, other
    schemes, IP addresses, surrounding spaces)."""
    if not isinstance(link, str) or link != link.strip() or "\\" in link or CONTROL.search(link):
        return None
    try:
        parts = urlsplit(link)
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not host or "@" in parts.netloc:
        return None
    host = host.rstrip(".")
    return host if HOST.fullmatch(host) else None


def host_allowed(host: str | None, allowed: Iterable[str]) -> bool:
    return bool(host) and any(host == h or host.endswith("." + h) for h in allowed)


def preview(value: str) -> str:
    """Enough to recognise a token, not enough to use it."""
    return "••••" + (value[-4:] if len(value) >= 16 else "")


def merge_headers(auto: dict[str, str], own: dict[str, str]) -> dict[str, str]:
    """`auto` plus `own`; a header `own` has wins, whatever its case."""
    taken = {k.lower() for k in own}
    return {**{k: v for k, v in auto.items() if k.lower() not in taken}, **own}


def scope_key(scope: int) -> str:
    return SHARED_KEY if scope == SHARED else f"{SHARED_KEY}:{scope}"


_EMPTY: MappingProxyType = MappingProxyType({})


class Variables:
    """All scopes in memory. Changed only through put/delete/drop_scope, which
    write the database first and swap the new state in afterwards, so a
    failed save changes nothing and readers never see half a change."""

    def __init__(self, store):
        self.store = store
        self.ready = asyncio.Event()     # load() is over; the scheduler waits for it
        self.loaded = False              # the stored entries are in memory
        self._read_at = 0.0              # when they were last read from the database
        self._specs: dict[str, VarSpec] = {}
        self._scopes: dict[int, MappingProxyType] = {}
        self._retired: dict[str, str] = {}   # old value → name, redacted until the restart
        self._pairs: tuple[tuple[str, str], ...] = ()
        self._lock = asyncio.Lock()

    # ── declared by plugins ─────────────────────────────────────────
    def declare(self, specs: Iterable[VarSpec]) -> None:
        for spec in specs:
            try:
                name = clean_name(spec.name)
            except VarError:
                LOG.warning("Variable name %r of a plugin ignored: not a valid name", spec.name)
                continue
            if name in self._specs:
                LOG.warning("Variable %s is declared twice; the first one is used", name)
                continue
            self._specs[name] = spec
        self._rebuild()

    @property
    def specs(self) -> dict[str, VarSpec]:
        return dict(self._specs)

    # ── loading ─────────────────────────────────────────────────────
    async def load(self) -> bool:
        """Once at start, after the first MongoDB pull: on a new disk the rows
        exist only there. Never raises; sets `ready` in any case."""
        try:
            await self.store.sync.ready.wait()
            async with self._lock:  # a save in between must not be read over
                return self.loaded or await self._read()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            LOG.error("Variables could not be read (%s); links with {{NAME}} will fail", type(e).__name__)
            return False
        finally:
            self.ready.set()

    async def usable(self) -> bool:
        """For a download: wait for the boot load, then refresh(). False: the
        entries are not known, so neither links nor headers can be filled in
        honestly."""
        await self.ready.wait()
        return await self.refresh()

    async def refresh(self) -> bool:
        """Read the stored entries again when that is due: the boot load could
        not read the database, or MongoDB delivered rows since (its first pull
        can come late, after an outage at start). Cheap when nothing is due."""
        if not self._stale():
            return True
        if not self.store.sync.ready.is_set():
            return False
        async with self._lock:
            return not self._stale() or await self._read()

    def _stale(self) -> bool:
        return not self.loaded or self.store.sync.last_pull >= self._read_at

    async def _read(self) -> bool:
        started = time.time()
        try:
            rows = await self.store.items(SHARED_KEY)
        except Exception as e:
            LOG.error("Variables could not be read: %s", type(e).__name__)
            return False
        scopes: dict[int, MappingProxyType] = {}
        for key, stored in rows.items():
            scope = SHARED if key == SHARED_KEY else _scope_of(key)
            if scope is None:
                continue
            if not isinstance(stored, dict):
                LOG.warning("Stored variables of %s ignored: not readable", _who(scope))
                continue
            entries = {}
            for raw_name, raw in stored.items():
                try:
                    name = clean_name(raw_name)
                    if not isinstance(raw, dict):
                        raise VarError("not readable")
                    entries[name] = self._entry(name, raw.get("value"), raw.get("hosts"), raw.get("header"),
                                                raw.get("note"), raw.get("updated"), raw.get("by"))
                except (VarError, ValueError, TypeError) as e:
                    if not self.loaded:  # once, not on every save
                        LOG.warning("Stored variable %s ignored: %s", str(raw_name)[:40], e)
            if entries:
                scopes[scope] = MappingProxyType(entries)
        first = not self.loaded
        self._scopes, self._read_at, self.loaded = scopes, started, True
        self._rebuild()
        if first:
            shared = len(scopes.get(SHARED, {}))
            LOG.info("Variables: %d shared, %d personal", shared, sum(len(s) for k, s in scopes.items() if k))
        return True

    # ── changing ────────────────────────────────────────────────────
    def _entry(self, name: str, value: Any, hosts: Any, header: Any, note: Any, updated: Any, by: Any) -> dict:
        spec = self._specs.get(name)
        if spec:
            hosts, header = [], ""
            if spec.clean and isinstance(value, str):
                try:
                    value = spec.clean(value.strip())
                except ValueError as e:
                    raise VarError(str(e) or "Value: not usable.") from None
                except Exception as e:
                    raise VarError(f"Value: not usable ({type(e).__name__}).") from None
        header = clean_header(header)
        hosts = clean_hosts(hosts)
        if header and not hosts:
            raise VarError("Domain: needed for a header — where may it be sent?")
        try:
            updated = float(updated or 0)
        except (TypeError, ValueError):
            updated = 0.0
        return {"value": clean_value(value, header), "hosts": hosts, "header": header,
                "note": clean_note(note), "updated": updated, "by": str(by or "")}

    async def put(self, scope: int, name: Any, *, value: Any = None, hosts: Any = None, header: Any = None,
                  note: Any = None, new: bool = False, by: str = "") -> str:
        """Add or change one entry. A field left as None stays as it is. The
        value may be left out only while the domains (as a set) and the header
        stay the same: reading access must not be enough to send a saved
        secret somewhere else."""
        scope = _scope(scope)
        name = clean_name(name)
        async with self._lock:
            await self._reread()
            entries = dict(self._scopes.get(scope, _EMPTY))
            old = entries.get(name)
            if old is not None and new:
                raise VarExists(f"{name} exists already.")
            limit = MAX_SHARED if scope == SHARED else MAX_PERSONAL
            if old is None and len(entries) >= limit:
                raise VarError(f"At most {limit} entries.")
            base = old or {"value": None, "hosts": [], "header": "", "note": ""}
            new_hosts = base["hosts"] if hosts is None else clean_hosts(hosts)
            new_header = base["header"] if header is None else clean_header(header)
            if name in self._specs:
                new_hosts, new_header = [], ""
            if value is None or value == "":
                if old is None:
                    raise VarError("Value: it is empty.")
                if set(new_hosts) != set(old["hosts"]) or new_header.lower() != old["header"].lower():
                    raise VarError("Enter the value again to change the domain or the header.")
                value = old["value"]
            entry = self._entry(name, value, new_hosts, new_header, base["note"] if note is None else note,
                                time.time(), by)
            entries[name] = entry
            await self._save(scope, entries)
            if old and old["value"] != entry["value"]:
                self._retire(name, old["value"])
            self._swap(scope, entries)
            LOG.info("Variable %s saved (%s, by %s)", name, _who(scope), by or "?")
            return name

    async def delete(self, scope: int, name: Any, by: str = "") -> bool:
        scope = _scope(scope)
        name = clean_name(name)
        async with self._lock:
            await self._reread()
            entries = dict(self._scopes.get(scope, _EMPTY))
            old = entries.pop(name, None)
            if old is None:
                return False
            await self._save(scope, entries)
            self._retire(name, old["value"])
            self._swap(scope, entries)
            LOG.info("Variable %s deleted (%s, by %s)", name, _who(scope), by or "?")
            return True

    async def drop_scope(self, user_id: int) -> int:
        """A user lost access: their own variables go with it."""
        user_id = int(user_id)
        if user_id == SHARED:
            return 0
        async with self._lock:
            await self._reread()
            old = self._scopes.get(user_id, _EMPTY)
            if not old:
                return 0
            await self._save(user_id, {})
            for name, entry in old.items():
                self._retire(name, entry["value"])
            self._swap(user_id, {})
            LOG.info("Variables of %s removed (%d)", _who(user_id), len(old))
            return len(old)

    async def _reread(self) -> None:
        """Before a change, under the lock: the stored entries as they are
        NOW, so that rows MongoDB delivered late are kept and not overwritten
        by an older picture in memory. Writing before the first pull would
        overwrite what only MongoDB has (a new disk)."""
        if not self.store.sync.ready.is_set():
            raise NotSaved("Not saved — the variables are still loading. Try again in a moment.")
        if not await self._read():
            raise NotSaved("Not saved — the database did not answer. Nothing was changed.")

    async def _save(self, scope: int, entries: dict) -> None:
        try:
            if entries:
                await self.store.set(scope_key(scope), entries)
            else:
                await self.store.unset(scope_key(scope))
        except Exception as e:
            # Only the type: some driver errors echo the document they failed on.
            LOG.error("Variables of %s not saved: %s", _who(scope), type(e).__name__)
            raise NotSaved("Not saved — the database did not answer. Nothing was changed.") from None

    def _swap(self, scope: int, entries: dict) -> None:
        scopes = dict(self._scopes)
        if entries:
            scopes[scope] = MappingProxyType(dict(entries))
        else:
            scopes.pop(scope, None)
        self._scopes = scopes
        self._rebuild()

    def _retire(self, name: str, value: str) -> None:
        """A replaced or deleted value may still be in the output of a running
        download: keep hiding it."""
        if not self._secret(name):
            return
        self._retired.pop(value, None)
        self._retired[value] = name
        while len(self._retired) > KEEP_RETIRED:
            self._retired.pop(next(iter(self._retired)))

    def _rebuild(self) -> None:
        """The redaction list, precomputed and immutable: redact() runs in
        logging threads while a coroutine may be changing the entries."""
        found: dict[str, str] = {}
        sources = []  # the current names first: a value moved to another name shows the new one
        for entries in self._scopes.values():
            sources += [(e["value"], n) for n, e in entries.items() if self._secret(n)]
        sources += list(self._retired.items())
        for value, name in sources:
            if len(value) < MIN_REDACT:
                continue
            for form in (value, quote(value, safe=""), quote(value), quote_plus(value)):
                found.setdefault(form, name)
        self._pairs = tuple(sorted(((f, f"<{n}>") for f, n in found.items()), key=lambda p: -len(p[0])))

    def _secret(self, name: str) -> bool:
        spec = self._specs.get(name)
        return spec.secret if spec else True

    # ── reading ─────────────────────────────────────────────────────
    def _view(self, user_id: int) -> dict:
        """The shared entries, overlaid by name with the user's own."""
        shared = self._scopes.get(SHARED, _EMPTY)
        own = self._scopes.get(int(user_id or 0), _EMPTY) if user_id else _EMPTY
        return {**shared, **own} if own else dict(shared)

    def get(self, user_id: int, name: str) -> str:
        """The value a job of this user gets; "" when there is none (never None)."""
        entry = self._view(user_id).get(name)
        return entry["value"] if entry else ""

    def exists(self, scope: int, name: str) -> bool:
        return name in self._scopes.get(int(scope), _EMPTY)

    def count(self, scope: int) -> int:
        return len(self._scopes.get(int(scope), _EMPTY))

    def describe(self, scope: int = SHARED) -> list[dict]:
        """For panels and APIs: everything except the value. Shared: what
        plugins declared first, then the rest by name."""
        scope = int(scope)
        entries = self._scopes.get(scope, _EMPTY)
        names = list(self._specs) if scope == SHARED else []
        names += sorted(n for n in entries if n not in names)
        out = []
        for name in names:
            spec, entry = self._specs.get(name), entries.get(name)
            secret = spec.secret if spec else True
            value = entry["value"] if entry else ""
            out.append({
                "name": name, "scope": "shared" if scope == SHARED else "personal", "declared": bool(spec),
                "set": bool(entry), "secret": secret, "label": spec.label if spec else "",
                "help": spec.help if spec else "",
                "preview": (preview(value) if secret else value) if entry else "", "length": len(value),
                "hosts": list(entry["hosts"]) if entry else [], "header": entry["header"] if entry else "",
                "note": entry["note"] if entry else "", "updated": entry["updated"] if entry else 0,
            })
        return out

    # ── using ───────────────────────────────────────────────────────
    def expand(self, user_id: int, link: str) -> str:
        """The link with every {{NAME}} filled in that may go to its host.
        Only after the host: a placeholder there is never filled."""
        if not isinstance(link, str) or "{{" not in link:
            return link
        host = link_host(link)
        head = _AUTHORITY.match(link)
        if not host or not head:
            return link
        view = self._view(user_id)

        def fill(match: re.Match) -> str:
            entry = view.get(match.group(1))
            if entry and entry["hosts"] and host_allowed(host, entry["hosts"]):
                return entry["value"]
            return match.group(0)
        return link[:head.end()] + PLACEHOLDER.sub(fill, link[head.end():])

    def problem(self, user_id: int, link: str) -> str:
        """Why this link can't be downloaded as it is, or "". The scheduler
        fails the file with it at once: a link with a {{NAME}} left in it
        would only end in a puzzling 400 or 404 after several tries."""
        if not isinstance(link, str) or "{{" not in link:
            return ""
        filled = self.expand(user_id, link)
        match = PLACEHOLDER.search(filled)
        if match:
            name = match.group(1)
            entry = self._view(user_id).get(name)
            if not entry:
                return f"variable {name} is not set (add it with /var or on the dashboard)"
            host = link_host(link)
            return (f"variable {name} may not be sent to {host or 'this link'} "
                    f"(its domains: {', '.join(entry['hosts']) or 'none'})")
        if link_host(filled) != link_host(link):
            names = ", ".join(sorted(set(PLACEHOLDER.findall(link))))
            return f"variable {names} would change the link's host"
        return ""

    def headers_for(self, user_id: int, url: str) -> dict[str, str]:
        """The headers this user's download of `url` gets: own entries first,
        then shared ones, each by name; the first one for a header name wins."""
        host = link_host(url)
        if not host:
            return {}
        own = self._scopes.get(int(user_id or 0), _EMPTY) if user_id else _EMPTY
        shared = self._scopes.get(SHARED, _EMPTY)
        out: dict[str, str] = {}
        taken: set[str] = set()
        for entries, skip in ((own, _EMPTY), (shared, own)):
            for name in sorted(entries):
                entry = entries[name]
                header = entry["header"]
                if (name not in skip and header and header.lower() not in taken
                        and host_allowed(host, entry["hosts"])):
                    out[header] = entry["value"]
                    taken.add(header.lower())
        return out

    def redact(self, text: Any) -> Any:
        """`text` with every secret value (of every scope) replaced by <NAME>.
        Safe to call from any thread."""
        if not isinstance(text, str) or not text:
            return text
        for form, replacement in self._pairs:
            if form in text:
                text = text.replace(form, replacement)
        return text


def _scope(scope: Any) -> int:
    """0 (shared) or a Telegram user id."""
    if isinstance(scope, bool) or not isinstance(scope, int) or scope < 0:
        raise VarError("Scope: 0 for the shared entries or a user id.")
    return scope


def _scope_of(key: str) -> int | None:
    rest = key[len(SHARED_KEY) + 1:] if key.startswith(SHARED_KEY + ":") else ""
    return int(rest) if rest.isdigit() and int(rest) > 0 else None


def _who(scope: int) -> str:
    return "shared" if scope == SHARED else f"user {scope}"
