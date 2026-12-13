"""Checking and repairing the library file.

Plain sqlite3 and synchronous: callers run these in a thread
(`utils.aio.in_thread`), and only while the bot has the file closed (before
`Database.open()`). Nothing here logs row contents, links or settings:
counts only.

Why it exists:

* A restored backup can be damaged ("database disk image is malformed").
  Using it as it is made every later write fail, and the pinned backup is
  restored again at every boot. So a file is checked before it is used, and
  a damaged one is SALVAGED: every row that can still be read is copied into
  a fresh file.
* A damaged backup must never stop the boot: the backup is a head start,
  not a requirement.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

from telebatch.db.schema import MIGRATIONS, SYNCED, has_fts, migrate

SIDECARS = ("-wal", "-shm", "-journal")
# SQLITE_IOERR, SQLITE_CORRUPT, SQLITE_NOTADB (primary result codes)
DAMAGE_CODES = {10, 11, 26}
DAMAGE_WORDS = ("malformed", "not a database", "disk i/o")
# Copied in this order, then every other synced table (a table added by a
# later migration). The rest is rebuilt (batch_stats and items_fts by the
# batch_items triggers) or belongs to the old file only (meta, outbox). A new
# table that is neither synced nor rebuilt by a trigger must be added here.
COPY_ORDER = ("files", "batches", "batch_items", "queue", "failures", "kv", "events")
FALLBACK_RANGE = (1, 10_000_000)  # when even min/max(rowid) can't be read
GIVE_UP_AFTER = 3                 # unreadable chunks in a row, in the fallback range


class LibraryError(RuntimeError):
    """Something about the library file; the message is fit for the log and
    for the owners."""


class SalvageError(LibraryError):
    """Nothing usable could be copied out of a damaged file."""


class SalvageTimeout(SalvageError):
    """The salvage took longer than its budget."""


class RestoreFailed(LibraryError):
    """A downloaded backup could not be put in place."""


class RepairFailed(LibraryError):
    """The live file is damaged and could not be repaired; it was moved aside."""


class RepairSkipped(LibraryError):
    """The live file is damaged, but there is no room to repair it."""


@dataclass
class SalvageReport:
    copied: int = 0
    unreadable: int = 0
    per_table: dict[str, int] = field(default_factory=dict)
    seconds: float = 0.0

    def note(self) -> str:
        return (f"{self.copied:,} rows copied into a fresh file, "
                f"{self.unreadable:,} unreadable rows left out")


def stamp() -> str:
    """For file names: UTC, so names sort and never depend on TIMEZONE."""
    return time.strftime("%Y%m%d-%H%M%SZ", time.gmtime())


def sidecars(path: Path) -> list[Path]:
    path = Path(path)
    return [path.with_name(path.name + suffix) for suffix in SIDECARS]


def remove_sidecars(path: Path) -> None:
    """-wal/-shm/-journal next to a file that is about to be REPLACED belong
    to the older file: SQLite would replay them onto the new one and damage
    it. (The -wal of a live file is committed data: never call this on one
    that is still to be used.)"""
    for extra in sidecars(path):
        extra.unlink(missing_ok=True)


def remove_with_sidecars(path: Path) -> None:
    Path(path).unlink(missing_ok=True)
    remove_sidecars(path)


def has_library(path: Path) -> bool:
    """A library file with something in it. A 0-byte file is what a stray
    connection leaves behind: a fresh disk, as far as restoring goes. (Once
    TeleBatch has opened a file it is never 0 bytes: switching to WAL writes
    the first page. A -wal without its file is a remnant, not a library.)"""
    try:
        return Path(path).stat().st_size > 0
    except FileNotFoundError:
        return False


def _read_only(path: Path) -> sqlite3.Connection:
    """Never creates the file, never checkpoints or deletes its -wal: the
    file is left exactly as it was (evidence, if it is damaged)."""
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=30,
                           isolation_level=None)
    conn.execute("PRAGMA query_only = ON")
    return conn


def is_damage(error: BaseException) -> bool:
    """Is this SQLite telling us the file itself is broken? Retrying such a
    write is pointless."""
    if not isinstance(error, sqlite3.DatabaseError):
        return False
    code = getattr(error, "sqlite_errorcode", None)
    if isinstance(code, int) and code & 0xFF in DAMAGE_CODES:
        return True
    text = str(error).lower()
    return any(word in text for word in DAMAGE_WORDS)


def quick_check(path: Path, limit: int = 5) -> list[str]:
    """[] when SQLite finds nothing wrong, else its first complaints. Errors
    that say nothing about the file (busy, can't open) are raised: they are
    no reason to move a file aside."""
    try:
        conn = _read_only(path)
        try:
            rows = [r[0] for r in conn.execute(f"PRAGMA quick_check({int(limit)})").fetchall()]
        finally:
            conn.close()
    except sqlite3.DatabaseError as e:
        if is_damage(e):
            return [str(e) or type(e).__name__]
        raise
    return [] if rows == ["ok"] else [str(r) for r in rows]


def free_space_ok(path: Path) -> bool:
    """Room for a salvaged copy next to the damaged file (plus a margin)."""
    path = Path(path)
    needed = sum(p.stat().st_size for p in (path, path.with_name(path.name + "-wal")) if p.exists())
    return shutil.disk_usage(path.parent).free >= needed * 1.2


def salvage(src: Path, dst: Path, *, step: int = 5000, budget_s: float = 600) -> SalvageReport:
    """Copy every row of `src` that can still be read into a new file `dst`.

    `dst` is built by TeleBatch's own migrate(), never from src's
    sqlite_master: the FTS5 table makes shadow tables that would collide,
    and triggers would be duplicated. migrate() leaves meta mute='1' (no
    outbox notes for the copy) and needs_full_push='1', so the next sync
    re-notes every row and pulls everything: that replaces the lost outbox.

    Rows are read by rowid range with NOT INDEXED, so a damaged index can't
    make a read fail or skip rows (indexes are rebuilt in dst). A range that
    fails is read again one rowid at a time; each rowid that still fails is
    counted as unreadable (approximate: a missing rowid on a bad page counts
    too)."""
    src, dst = Path(src), Path(dst)
    started = time.monotonic()
    deadline = started + budget_s
    remove_with_sidecars(dst)
    report = SalvageReport()
    source = _read_only(src)
    target = None
    try:
        try:
            version = source.execute("PRAGMA user_version").fetchone()[0]
            present = {r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        except sqlite3.DatabaseError as e:
            raise SalvageError(f"its table list can't be read ({e})") from None
        if version > len(MIGRATIONS):
            raise SalvageError(f"made by a newer TeleBatch (schema {version})")
        target = sqlite3.connect(dst, isolation_level=None)
        target.execute("PRAGMA journal_mode = MEMORY")  # a scratch file until it is checked
        target.execute("PRAGMA synchronous = OFF")
        migrate(target)
        target.execute("BEGIN")
        for table in copy_order(present):
            copied, lost = _copy_table(source, target, table, step, deadline)
            report.per_table[table] = copied
            report.copied += copied
            report.unreadable += lost
        target.execute("COMMIT")
        if has_fts(target):
            target.execute("INSERT INTO items_fts (items_fts) VALUES ('rebuild')")
    except BaseException:
        if target is not None:
            target.close()
            target = None
        remove_with_sidecars(dst)
        raise
    finally:
        source.close()
        if target is not None:
            target.close()
    if not report.copied and report.unreadable:
        remove_with_sidecars(dst)
        raise SalvageError("no row could be read")
    with open(dst, "rb+") as f:  # synchronous was off while copying
        os.fsync(f.fileno())
    problems = quick_check(dst)
    if problems:
        remove_with_sidecars(dst)
        raise SalvageError(f"the copy is not clean either ({problems[0]})")
    report.seconds = round(time.monotonic() - started, 2)
    return report


def copy_order(present: set[str]) -> list[str]:
    """The tables a salvage copies, of those `present` in the damaged file."""
    order = [*COPY_ORDER, *sorted(set(SYNCED) - set(COPY_ORDER))]
    return [table for table in order if table in present]


def _copy_table(source: sqlite3.Connection, target: sqlite3.Connection, table: str, step: int,
                deadline: float) -> tuple[int, int]:
    try:
        theirs = [r[1] for r in source.execute(f'PRAGMA table_info("{table}")')]
    except sqlite3.DatabaseError:
        return 0, 0
    ours = {r[1] for r in target.execute(f'PRAGMA table_info("{table}")')}
    columns = [c for c in theirs if c in ours]
    if not columns:
        return 0, 0
    names = ", ".join(f'"{c}"' for c in columns)
    read = f'SELECT {names} FROM "{table}" NOT INDEXED WHERE rowid >= ? AND rowid < ?'
    insert = f'INSERT OR IGNORE INTO "{table}" ({names}) VALUES ({", ".join("?" * len(columns))})'
    fallback = False
    try:
        low, high = source.execute(f'SELECT min(rowid), max(rowid) FROM "{table}" NOT INDEXED').fetchone()
    except sqlite3.DatabaseError:
        (low, high), fallback = FALLBACK_RANGE, True
    if low is None:
        return 0, 0
    copied = lost = dead = 0
    start = low
    while start <= high:
        if time.monotonic() >= deadline:
            raise SalvageTimeout("the salvage took too long")
        try:
            rows = source.execute(read, (start, start + step)).fetchall()
            bad = 0
        except sqlite3.DatabaseError:
            rows, bad = [], 0
            for rowid in range(start, start + step):  # the damaged stretch, row by row
                if rowid % 500 == 0 and time.monotonic() >= deadline:
                    raise SalvageTimeout("the salvage took too long") from None
                try:
                    rows += source.execute(read, (rowid, rowid + 1)).fetchall()
                except sqlite3.DatabaseError:
                    bad += 1
        lost += bad
        if rows:
            copied += max(target.executemany(insert, rows).rowcount, 0)
        # In the guessed range a damaged root fails everywhere: don't try
        # ten million rowids one by one.
        dead = dead + 1 if fallback and bad and not rows else 0
        if dead >= GIVE_UP_AFTER:
            break
        start += step
    return copied, lost


def install(src: Path, target: Path) -> str:
    """Check `src` (a downloaded backup), salvage it if it is damaged, and
    move it into place as `target`. → what happened, for the log. Raises
    RestoreFailed when nothing usable came out of it.

    Only before the database is opened: on Windows an open file can't be
    replaced, and on Linux an open connection keeps writing to the old one."""
    src, target = Path(src), Path(target)
    remove_sidecars(src)
    problems = quick_check(src)
    note = "checked, no problem found"
    if problems:
        fixed = src.with_name(src.name + ".salvage")
        try:
            report = salvage(src, fixed)
        except Exception as e:
            remove_with_sidecars(fixed)
            raise RestoreFailed(f"the backup is damaged ({problems[0]}) and could not be repaired: {e}") from e
        remove_sidecars(src)
        os.replace(fixed, src)
        note = f"was damaged: {report.note()}"
    remove_sidecars(src)
    remove_sidecars(target)  # they belong to an older file
    os.replace(src, target)
    return note


def move_aside(path: Path, when: str) -> Path:
    """Keep a damaged file as evidence, together with its -wal/-shm (renamed
    alike, so SQLite still finds them if somebody opens it). Never deleted."""
    path = Path(path)
    aside = path.with_name(f"{path.name}.damaged-{when}")
    for suffix in ("", *SIDECARS):
        part = path.with_name(path.name + suffix)
        if part.exists():
            os.replace(part, aside.with_name(aside.name + suffix))
    return aside


def repair_in_place(path: Path, when: str) -> str | None:
    """Boot check of an existing library file. None when it is healthy.

    Its own -wal is part of it (committed data): it is checked and salvaged
    with the file, then moved aside with it, never deleted. Raises
    RepairSkipped (not enough disk: nothing was changed) or RepairFailed
    (moved aside: start as on a fresh disk)."""
    path = Path(path)
    problems = quick_check(path)
    if not problems:
        return None
    if not free_space_ok(path):
        raise RepairSkipped(f"the library file is damaged ({problems[0]}) and there is not enough free disk "
                            f"to repair it")
    fixed = path.with_name(path.name + ".salvage")
    try:
        report = salvage(path, fixed)
    except Exception as e:
        remove_with_sidecars(fixed)
        aside = move_aside(path, when)
        raise RepairFailed(f"the library file is damaged ({problems[0]}) and could not be repaired ({e}); "
                           f"it was kept as {aside.name}") from e
    aside = move_aside(path, when)
    os.replace(fixed, path)
    return f"was damaged ({problems[0]}): {report.note()}; the damaged file is kept as {aside.name}"
