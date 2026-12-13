"""/control: the owner changes live settings from Telegram.

    /control                      the panel (groups → ➖ value ➕, reset)
    /control heavy_slots          one setting: value, default, range
    /control heavy_slots 3        set it ("off" for a 0 that means off)
    /control heavy_slots default  back to the environment's value

Buttons carry no state: "ctl:<action>:<key or group>" (at most 64 bytes,
Telegram's limit), so a panel keeps working after a restart. A button from
an older version naming a key that no longer exists says so instead of
failing. Every change goes through LiveSettings: checked, stored, applied.
"""
from __future__ import annotations

import logging
from html import escape

from telebatch.bot.access import Level
from telebatch.bot.router import button, command, keyboard
from telebatch.core.live import NOT_SAVED

LOG = logging.getLogger("telebatch.bot")

PREFIX = "ctl"
STALE = "This panel is from another version. Send /control again."
RESET_WORDS = ("default", "reset", "env")
ALERT = 190  # Telegram allows 200 characters in a button's answer


def _find(live, name: str):
    """A setting by key or environment name, any case."""
    wanted = name.strip().lower()
    for spec in live.specs():
        if wanted in (spec.key, spec.env.lower()):
            return spec
    return None


def _typed(spec, raw: str):
    """What a person typed, in the shape parse() takes: "off" empties a list
    or a text, a choice may be written in any case."""
    if raw.lower() == "off" and spec.kind in ("ids", "text"):
        return [] if spec.kind == "ids" else ""
    if spec.kind == "choice":
        return next((c for c in spec.choices if str(c).lower() == raw.lower()), raw)
    return raw


def _hint(spec) -> str:
    """How to type a value, for the middle button."""
    text = f"Send /control {spec.key} followed by the new value"
    if spec.kind == "int":
        text += f" ({spec.lo}–{spec.hi} {spec.unit}".rstrip() + (f", 0 = {spec.zero}" if spec.zero else "") + ")"
    elif spec.kind == "ids":
        text += " (ids separated by spaces, or off)"
    return text + "."


def _line(live, spec) -> str:
    value = escape(spec.show(live.get(spec.key)))
    if live.is_changed(spec.key):
        return f"• {escape(spec.short)}: <b>{value}</b> ✏️"
    return f"• {escape(spec.short)}: {value}"


def home(live) -> tuple[str, list]:
    lines = ["🎛 <b>Bot control</b>"]
    for group in live.groups():
        lines += ["", f"<b>{escape(group)}</b>", *(_line(live, s) for s in live.specs(group))]
    lines += ["", "<i>✏️ = changed here (saved, survives restarts). Changes apply at once. "
                  "Running files are never interrupted.</i>"]
    groups = [(group, f"{PREFIX}:g:{group}") for group in live.groups()]
    rows = [groups[i:i + 2] for i in range(0, len(groups), 2)]
    rows.append([("🔄 Refresh", f"{PREFIX}:home"), ("✖️ Close", f"{PREFIX}:close")])
    return "\n".join(lines), rows


def group_view(live, group: str) -> tuple[str, list]:
    specs = live.specs(group)
    if not specs:
        raise KeyError(group)
    lines = [f"🎛 <b>{escape(group)}</b>"]
    rows: list[list[tuple[str, str]]] = []
    resets: list[tuple[str, str]] = []
    for s in specs:
        shown = s.show(live.get(s.key))
        lines += ["", f"<b>{escape(s.label)}</b>: {escape(shown)}{' ✏️' if live.is_changed(s.key) else ''}"]
        if s.help:
            lines.append(f"<i>{escape(s.help)}</i>")
        lines.append(f"<code>/control {s.key}</code>"
                     + (f" · {s.lo}–{s.hi} {escape(s.unit)}".rstrip() if s.kind == "int" else ""))
        label = f"{s.short}: {shown}"
        if s.kind == "int":
            rows.append([("➖", f"{PREFIX}:dn:{s.key}"), (label, f"{PREFIX}:i:{s.key}"), ("➕", f"{PREFIX}:up:{s.key}")])
        elif s.kind in ("bool", "choice"):
            rows.append([(label, f"{PREFIX}:nx:{s.key}")])
        else:
            rows.append([(f"✏️ {label}", f"{PREFIX}:ed:{s.key}")])
        if live.is_changed(s.key):
            resets.append((f"↩️ {s.short} → default ({s.show(s.default)})", f"{PREFIX}:rs:{s.key}"))
    rows += [resets[i:i + 2] for i in range(0, len(resets), 2)]
    rows.append([("⬅️ Back", f"{PREFIX}:home"), ("🔄 Refresh", f"{PREFIX}:g:{group}"), ("✖️ Close", f"{PREFIX}:close")])
    return "\n".join(lines), rows


def describe_one(live, spec) -> str:
    value, default = spec.show(live.get(spec.key)), spec.show(spec.default)
    lines = [f"🎛 <b>{escape(spec.label)}</b>: {escape(value)}" + (" ✏️" if live.is_changed(spec.key) else ""),
             f"<i>{escape(spec.help)}</i>" if spec.help else "",
             f"Default (environment {escape(spec.env)}): {escape(default)}" if spec.env else f"Default: {escape(default)}"]
    if spec.kind == "int":
        lines.append(f"Range: {spec.lo} to {spec.hi} {escape(spec.unit)}".rstrip()
                     + (f" (0 = {escape(spec.zero)})" if spec.zero else ""))
    elif spec.kind == "choice":
        lines.append("Choices: " + ", ".join(escape(str(c)) for c in spec.choices))
    lines.append(f"\nChange: <code>/control {spec.key} value</code> · reset: <code>/control {spec.key} default</code>")
    return "\n".join(line for line in lines if line)


@command("control", "Limits, slots and timeouts, live", Level.OWNER, "[setting value|default]")
async def control(app, message, args: str) -> None:
    live = app.live
    if not args:
        text, rows = home(live)
        await message.reply_text(text, reply_markup=keyboard(rows))
        return
    name, *rest = args.split(None, 1)
    spec = _find(live, name)
    if spec is None:
        await message.reply_text("Unknown setting. Send /control for the list.")
        return
    raw = rest[0].strip() if rest else ""
    if not raw:
        await message.reply_text(describe_one(live, spec))
        return
    by = f"/control by {message.from_user.id}"
    before = spec.show(live.get(spec.key))
    try:
        if raw.lower() in RESET_WORDS:
            value = await live.reset(spec.key, by=by)
            await message.reply_text(f"↩️ <b>{escape(spec.label)}</b> is back to the default: {escape(spec.show(value))}")
            return
        value = await live.set(spec.key, _typed(spec, raw), by=by)
    except ValueError as e:
        await message.reply_text(f"⚠️ {escape(str(e))}")
        return
    except Exception:
        LOG.exception("Setting %s could not be saved", spec.key)
        await message.reply_text(f"⚠️ {escape(NOT_SAVED)}")
        return
    await message.reply_text(f"✅ <b>{escape(spec.label)}</b>: {escape(before)} → {escape(spec.show(value))}")


@button(PREFIX, Level.OWNER)
async def control_button(app, query, args: list[str]) -> None:
    live = app.live
    action, key = (args + ["", ""])[:2]
    if action == "close":
        await query.answer()
        await query.message.delete()
        return
    if action == "home":
        await query.answer()
        text, rows = home(live)
        await query.message.edit_text(text, reply_markup=keyboard(rows))
        return
    if action == "g":
        if key not in live.groups():
            await query.answer(STALE, show_alert=True)
            return
        await query.answer()
        await _redraw(query, live, key)
        return
    if key not in live or action not in ("up", "dn", "nx", "rs", "ed", "i"):
        await query.answer(STALE, show_alert=True)
        return
    spec = live.spec(key)
    if action in ("i", "ed"):
        await query.answer(_hint(spec)[:ALERT], show_alert=True)
        return
    by = f"panel by {query.from_user.id}"
    before = live.get(key)
    try:
        if action == "rs":
            value = await live.reset(key, by=by)
        elif action == "nx":
            value = await live.next_choice(key, by=by)
        else:
            value = await live.step(key, 1 if action == "up" else -1, by=by)
    except ValueError as e:
        await query.answer(str(e)[:ALERT], show_alert=True)
        return
    except Exception:
        LOG.exception("Setting %s could not be saved", key)
        await query.answer(NOT_SAVED, show_alert=True)
        return
    if action in ("up", "dn") and value == before:
        await query.answer(f"That is the {'highest' if action == 'up' else 'lowest'} value.", show_alert=True)
        return
    await query.answer(f"{spec.short}: {spec.show(value)}"[:ALERT])
    await _redraw(query, live, spec.group)


async def _redraw(query, live, group: str) -> None:
    text, rows = group_view(live, group)
    await query.message.edit_text(text, reply_markup=keyboard(rows))
