"""Settings that change while the bot runs (/control in the bot, the Settings
page on the dashboard), without a restart.

The environment gives the defaults (config.py). A change is stored as one kv
row "setting:<key>", so it reaches MongoDB through the outbox and the
Telegram backup with the rest of the kv table, and it wins over the
environment until it is reset ("Back to default").

Rules this file keeps:
* A value is checked BEFORE it is stored and stored BEFORE it is used: what
  a panel shows as saved survives a restart. If the store fails, nothing
  changes in memory and no callback runs; the caller gets the exception.
* Junk in the database (an unknown key, a wrong type, out of range) is
  skipped with a warning: the default applies and the bot still starts.
* One lock for every change and for the reload after a sync pull or a
  /restore: fast taps all count, and a reload can't put an old value back.
* Reset writes a tombstone (deleted = 1), never a DELETE: in a newer-wins
  merge an absent row says nothing, and an older copy would come back.
* 0, False and [] are values. "Changed" means "has a row", never truthiness.

Code reads a value when it uses it, through the read-only `Runtime` view:
`app.settings.heavy_slots`. Copying it into a constant, a default argument
or an attribute set in __init__ freezes it again. Where one decision uses a
value twice (a retry loop and its "last try" check), read it once into a
local, so a change applies to the next file and never half-way.

Stdlib only and no telebatch imports, so tests run the real thing.
"""
from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Collection, Iterable
from dataclasses import dataclass, field
from typing import Any

LOG = logging.getLogger("telebatch.settings")

KV_PREFIX = "setting:"   # the kv rows of changed settings
KINDS = ("int", "bool", "choice", "ids", "text")
# What /control and the dashboard say when the store failed (set() raised
# something other than ValueError / KeyError).
NOT_SAVED = "Not saved: the database did not answer. Nothing was changed."
_TRUE = ("1", "true", "on", "yes", "y")
_FALSE = ("0", "false", "off", "no", "n")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class Setting:
    """One setting. `default` is the environment's value; `scale` turns the
    shown value into the one the code uses (minutes × 60 = seconds); `zero`
    is what 0 means where it is special ("no limit", "off"); `check` may
    turn a parsed value into its canonical form or raise ValueError;
    `web=False` keeps it out of the dashboard (bot owners only)."""
    key: str
    label: str
    group: str
    kind: str
    default: Any
    help: str = ""
    lo: int | None = None
    hi: int | None = None
    step: int = 1
    unit: str = ""
    choices: tuple = ()
    zero: str = ""
    short: str = ""
    env: str = ""
    scale: int = 1
    web: bool = True
    check: Callable[[Any], Any] | None = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        # Keys and groups travel in Telegram button data (64 bytes at most).
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", self.key):
            raise ValueError(f"setting key {self.key!r}: lower case, digits and _, at most 40")
        if ":" in self.group or not 0 < len(self.group.encode()) <= 30:
            raise ValueError(f"setting {self.key}: group {self.group!r} needs 1-30 bytes and no ':'")
        if self.kind not in KINDS:
            raise ValueError(f"setting {self.key}: kind must be one of {', '.join(KINDS)}")
        if self.kind == "int" and (self.lo is None or self.hi is None or self.lo > self.hi):
            raise ValueError(f"setting {self.key}: a number needs lo <= hi")
        if self.kind == "choice" and not self.choices:
            raise ValueError(f"setting {self.key}: a choice needs choices")
        if self.kind in ("ids", "text") and self.hi is None:
            object.__setattr__(self, "hi", 50 if self.kind == "ids" else 200)
        object.__setattr__(self, "choices", tuple(self.choices))
        if not self.short:
            object.__setattr__(self, "short", self.label)

    # ── checking ────────────────────────────────────────────────────
    def parse(self, raw: Any) -> Any:
        """A valid value, or ValueError with a message for people."""
        value = getattr(self, f"_parse_{self.kind}")(raw)
        if self.check is not None:
            try:
                value = self.check(value)
            except ValueError as e:
                raise ValueError(f"{self.label}: {e}") from None
        return value

    def _parse_int(self, raw: Any) -> int:
        if isinstance(raw, bool):  # True is an int in Python
            raise ValueError(f"{self.label}: a whole number is needed.")
        if self.zero and isinstance(raw, str) and raw.strip().lower() in ("off", self.zero.lower()):
            raw = 0  # "/control backup_hours off"
        try:
            if isinstance(raw, float) and not raw.is_integer():
                raise ValueError
            if not isinstance(raw, (int, float, str)):
                raise TypeError
            value = int(raw.strip() if isinstance(raw, str) else raw)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{self.label}: a whole number is needed.") from None
        if not self.lo <= value <= self.hi:
            raise ValueError(f"{self.label}: allowed range is {self.lo} to {self.hi}.")
        return value

    def _parse_bool(self, raw: Any) -> bool:
        if isinstance(raw, bool):
            return raw
        text = str(raw).strip().lower() if isinstance(raw, (str, int)) else ""
        if text in _TRUE:
            return True
        if text in _FALSE:
            return False
        raise ValueError(f"{self.label}: on or off.")

    def _parse_choice(self, raw: Any) -> Any:
        if not isinstance(raw, (str, int)) or isinstance(raw, bool) or raw not in self.choices:
            raise ValueError(f"{self.label}: choose one of {', '.join(map(str, self.choices))}.")
        return raw

    def _parse_ids(self, raw: Any) -> list[int]:
        if isinstance(raw, (list, tuple)):
            items = list(raw)
        elif isinstance(raw, (str, int)) and not isinstance(raw, bool):
            items = [i for i in re.split(r"[\s,]+", str(raw).strip()) if i]
        else:
            raise ValueError(f"{self.label}: a list of Telegram user ids is needed.")
        ids: list[int] = []
        for item in items:
            try:
                if isinstance(item, bool) or not isinstance(item, (int, str)):
                    raise ValueError
                value = int(item)
            except ValueError:
                raise ValueError(f"{self.label}: '{item}' is not a Telegram user id.") from None
            if value <= 0:
                raise ValueError(f"{self.label}: '{item}' is not a Telegram user id.")
            if value not in ids:
                ids.append(value)
        if len(ids) > self.hi:
            raise ValueError(f"{self.label}: at most {self.hi} users.")
        return ids

    def _parse_text(self, raw: Any) -> str:
        if not isinstance(raw, str):
            raise ValueError(f"{self.label}: text is needed.")
        value = raw.strip()
        if len(value) > self.hi:
            raise ValueError(f"{self.label}: at most {self.hi} characters.")
        if _CONTROL.search(value):
            raise ValueError(f"{self.label}: line breaks and control characters are not allowed.")
        return value

    # ── showing ─────────────────────────────────────────────────────
    def show(self, value: Any) -> str:
        if self.kind == "bool":
            return "On" if value else "Off"
        if self.kind == "ids":
            return ", ".join(map(str, value)) or "nobody"
        if self.kind == "text":
            return value or self.zero or "off"
        if self.kind == "int" and value == 0 and self.zero:
            return self.zero
        return f"{value} {self.unit}".strip()


Load = Callable[[], Awaitable[dict[str, Any]]]
Save = Callable[[str, Any], Awaitable[None]]
Unset = Callable[[str], Awaitable[None]]


class LiveSettings:
    """The registry: every Setting, the changed values and who to tell."""

    def __init__(self, specs: Iterable[Setting]):
        self._specs: dict[str, Setting] = {}
        for spec in specs:
            if spec.key in self._specs:
                raise ValueError(f"duplicate setting {spec.key}")
            self._specs[spec.key] = spec
        self._values: dict[str, Any] = {}  # only what was changed
        self._callbacks: dict[str, list[Callable[[Any], Any]]] = {}
        self._lock = asyncio.Lock()
        self._load: Load | None = None
        self._save: Save | None = None
        self._unset: Unset | None = None

    # ── reading (synchronous and cheap: used on hot paths) ──────────
    def __contains__(self, key: object) -> bool:
        return key in self._specs

    def get(self, key: str) -> Any:
        """The value as shown and stored (job_timeout in minutes)."""
        spec = self._specs[key]
        return self._values[key] if key in self._values else spec.default

    def effective(self, key: str) -> Any:
        """The value the code uses (job_timeout in seconds)."""
        spec, value = self._specs[key], self.get(key)
        return value * spec.scale if spec.kind == "int" else value

    def is_changed(self, key: str) -> bool:
        return key in self._values

    def spec(self, key: str) -> Setting:
        return self._specs[key]

    def specs(self, group: str | None = None) -> list[Setting]:
        return [s for s in self._specs.values() if group is None or s.group == group]

    def groups(self) -> list[str]:
        return list(dict.fromkeys(s.group for s in self._specs.values()))

    def changed(self) -> list[str]:
        return [key for key in self._specs if key in self._values]

    def item(self, key: str) -> dict:
        """One setting for a panel or the API (it never holds a secret)."""
        s, value = self._specs[key], self.get(key)
        return {"key": s.key, "label": s.label, "short": s.short, "group": s.group, "kind": s.kind,
                "help": s.help, "lo": s.lo, "hi": s.hi, "step": s.step, "unit": s.unit, "zero": s.zero,
                "choices": list(s.choices), "value": value, "shown": s.show(value), "default": s.default,
                "shown_default": s.show(s.default), "changed": key in self._values, "env": s.env}

    def describe(self, web_only: bool = False) -> list[dict]:
        return [self.item(s.key) for s in self._specs.values() if s.web or not web_only]

    def on_web(self, key: object) -> bool:
        """May the dashboard see and change it? (web=False: only /control)"""
        return isinstance(key, str) and key in self._specs and self._specs[key].web

    def overridden(self, names: Collection[str]) -> list[str]:
        """Why an edited environment variable has no effect: for the start log."""
        return [f"{s.env}={s.default} from the environment is overridden by {s.show(self.get(s.key))} "
                f"set in /control or on the dashboard; reset it there to use the environment again."
                for s in self._specs.values() if s.env and s.env in names and s.key in self._values]

    # ── being told ──────────────────────────────────────────────────
    def on_change(self, keys: str | Iterable[str], callback: Callable[[Any], Any]) -> None:
        """callback(value) right after the value of any of `keys` changed: at
        the start, on a change, on a reset, after a reload. `value` is the
        stored one (job_timeout in minutes; `effective()` scales it). It
        must be quick and must not block; spawn a task for slow work."""
        for key in [keys] if isinstance(keys, str) else list(keys):
            if key not in self._specs:  # a typo must fail at once, not never fire
                raise KeyError(f"unknown setting {key}")
            self._callbacks.setdefault(key, []).append(callback)

    def _notify(self, key: str) -> None:
        for callback in self._callbacks.get(key, ()):
            try:
                callback(self.get(key))
            except Exception:
                LOG.exception("Setting %s: a change callback failed", key)

    # ── storage ─────────────────────────────────────────────────────
    def attach_store(self, load: Load, save: Save, unset: Unset) -> None:
        """load() -> {key: value}, save(key, value), unset(key); they raise
        when the store can't be reached."""
        self._load, self._save, self._unset = load, save, unset

    async def load(self) -> bool:
        """Once at the start, after the database opened and before anything
        uses a limit. Never raises: without a store the defaults apply and
        nothing stored is overwritten."""
        async with self._lock:
            done = await self._refresh() is not None
        if self._values:
            LOG.info("Settings from the database: %s",
                     ", ".join(f"{k}={self._specs[k].show(v)}" for k, v in self._values.items()))
        return done

    async def reload(self) -> bool:
        """After a sync pull or a /restore brought rows in. Never raises."""
        async with self._lock:
            moved = await self._refresh()
        for key in moved or ():
            LOG.info("Setting %s is now %s (from the database)", key, self._specs[key].show(self.get(key)))
        return moved is not None

    async def _refresh(self) -> list[str] | None:
        """Apply what is stored. The keys whose value moved, None on failure."""
        if self._load is None:
            return None
        try:
            stored = await self._load()
        except Exception as e:
            LOG.error("Settings could not be read (%s: %s); the current values stay", type(e).__name__, e)
            return None
        fresh: dict[str, Any] = {}
        for key, raw in (stored or {}).items():
            spec = self._specs.get(key)
            if spec is None:
                continue  # written by another version of the bot
            try:
                fresh[key] = spec.parse(raw)
            except ValueError as e:
                LOG.warning("Stored setting ignored, the default applies: %s", e)
        moved = []
        for key in dict.fromkeys([*self._values, *fresh]):
            before = self.get(key)
            if key in fresh:
                self._values[key] = fresh[key]
            else:
                self._values.pop(key, None)
            if self.get(key) != before:
                moved.append(key)
                self._notify(key)
        return moved

    # ── changing (one at a time) ────────────────────────────────────
    async def set(self, key: str, raw: Any, by: str = "") -> Any:
        """Check, store, apply. ValueError for a bad value, KeyError for an
        unknown key, the store's own error if it failed (nothing changed)."""
        async with self._lock:
            return await self._store(key, self._specs[key].parse(raw), by)

    async def step(self, key: str, direction: int, by: str = "") -> Any:
        """One step up (+1) or down (-1), stopping at the ends. A default
        outside the range may stay as it is, but a step never jumps the
        wrong way to get inside: "+" must not lower 40 to 32."""
        async with self._lock:
            spec = self._specs[key]
            if spec.kind != "int":
                raise ValueError(f"{spec.label} is not a number.")
            current = self.get(key)
            value = max(spec.lo, min(current + spec.step * (1 if direction > 0 else -1), spec.hi))
            if (direction > 0 and value <= current) or (direction < 0 and value >= current):
                return current
            return await self._store(key, value, by)

    async def next_choice(self, key: str, by: str = "") -> Any:
        """On/off flips; a choice moves to the next one."""
        async with self._lock:
            spec = self._specs[key]
            current = self.get(key)
            if spec.kind == "bool":
                return await self._store(key, not current, by)
            if spec.kind != "choice":
                raise ValueError(f"{spec.label} has no choices.")
            index = spec.choices.index(current) + 1 if current in spec.choices else 0
            return await self._store(key, spec.choices[index % len(spec.choices)], by)

    async def reset(self, key: str, by: str = "") -> Any:
        """Back to the environment's value. The stored row becomes a
        tombstone, so no older copy can come back through a merge."""
        async with self._lock:
            spec = self._specs[key]
            if key in self._values:
                if self._unset is None:
                    raise RuntimeError("settings have no store")
                await self._unset(key)
                before = self._values.pop(key)
                LOG.info("Setting %s: %s -> default %s (by %s)", key, spec.show(before),
                         spec.show(self.get(key)), by or "?")
                if self.get(key) != before:
                    self._notify(key)
            return self.get(key)

    async def _store(self, key: str, value: Any, by: str) -> Any:
        if self._save is None:
            raise RuntimeError("settings have no store")
        spec, before = self._specs[key], self.get(key)
        await self._save(key, value)  # raises: nothing changes
        self._values[key] = value
        LOG.info("Setting %s: %s -> %s (by %s)", key, spec.show(before), spec.show(value), by or "?")
        if value != before:
            self._notify(key)
        return value


class Runtime:
    """Settings as the code reads them: `app.settings.heavy_slots`.

    A changed live setting gives its value (scaled: job_timeout in seconds),
    everything else comes from the frozen environment Settings, so every
    existing read, plugins' `ctx.settings.X` included, is live without
    touching it. Read-only: change values with LiveSettings.set()."""

    __slots__ = ("_env", "_live")

    def __init__(self, env: Any, live: LiveSettings):
        object.__setattr__(self, "_env", env)
        object.__setattr__(self, "_live", live)

    @property
    def env(self) -> Any:
        """The environment's Settings (frozen)."""
        return self._env

    @property
    def live(self) -> LiveSettings:
        return self._live

    def __getattr__(self, name: str) -> Any:
        live, env = self._live, self._env  # slots: found without coming back here
        # Unchanged: exactly the environment's value (it may be finer than
        # the panel's unit); a setting without an env field: its default.
        if name in live and (live.is_changed(name) or not hasattr(env, name)):
            return live.effective(name)
        return getattr(env, name)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("settings are read-only; change a live one through LiveSettings")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("settings are read-only")

    def __repr__(self) -> str:
        return f"Runtime({self._env!r}, changed={self._live.changed()})"
