"""Pages shared as links: one self-contained HTML file in the dashboard's look.

Everything is inside the page: styles, one small script (search, sort,
filter chips, copy buttons, light/dark), no fonts, files or requests from
elsewhere. TeleBatch serves it under its own strict, sandboxed CSP
(security.share_headers), which allows exactly this script by its hash.

Callers hand PLAIN values to these helpers. Every value is masked and
escaped here, as it goes in (`esc`); never pre-escape (double escaping) and
never run a finished page through the masker (its rules would rewrite the
page's own CSS and script).

    html = page("Failed files", "Physics", [
        stats([("Failed", 12, "bad"), ("Kinds", 3, "")]),
        section("By reason", bars([("not found (404)", 9, 3), ("timed out", 3, 6)])),
        section("Files", table([("When", "time"), ("File", "text"), ("Reason", "chip")], rows)),
    ])

Pure: no app imports, so tests run the real code.
"""
from __future__ import annotations

import base64
import hashlib
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from html import escape

from telebatch.core.models import STAGES  # the data-stage values: one list for the dashboard and shares
from telebatch.utils import clock
from telebatch.utils.masking import mask

TONES = ("ok", "bad", "warn", "info", "vio")
# The dashboard's six accents (main.js), baked into the page as --a1/--a2.
ACCENTS = {"aurora": ("#8b5cf6", "#2dd4bf"), "ocean": ("#3b82f6", "#22d3ee"), "sunset": ("#f97316", "#ec4899"),
           "forest": ("#10b981", "#a3e635"), "rose": ("#f43f5e", "#a78bfa"), "gold": ("#eab308", "#fb923c")}

_masker: ContextVar[Callable[[str], str]] = ContextVar("share_masker", default=mask)


@contextmanager
def masking(masker: Callable[[str], str]) -> Iterator[None]:
    """Use this masker (the deployment's own secrets included) for every
    value of the pages built inside the block."""
    token = _masker.set(masker)
    try:
        yield
    finally:
        _masker.reset(token)


def esc(value) -> str:
    """Mask, then escape. Every value that enters a page passes here."""
    text = "" if value is None else str(value)
    return escape(_masker.get()(text), quote=True)


def _tone(tone) -> str:
    return tone if tone in TONES else ""


def _colour(value) -> str:
    """Attributes for a colour: a tone (ok, bad…), a palette index 0–8
    (a kind of failure) or a stage name."""
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, int):
        return f' data-k="{max(0, min(value, 8))}"'
    if value in STAGES:
        return f' data-stage="{value}"'
    return f' class="{_tone(value)}"' if _tone(value) else ""


def iso(ts: float) -> str:
    try:
        return datetime.fromtimestamp(float(ts), UTC).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError, TypeError):
        return ""


def when(ts) -> str:
    """A <time> for people, in TIMEZONE with its abbreviation."""
    stamp = iso(ts) if ts else ""
    return f'<time datetime="{stamp}">{esc(clock.stamp(ts))}</time>' if stamp else "–"


def cell(text, *, href: str | None = None, tone="", sort=None, detail: str | None = None,
         title: str | None = None) -> dict:
    """A table cell with more than text: a link, a colour (tone, palette
    index or stage), its own sort key, or a longer text that opens below."""
    return {"text": text, "href": href, "tone": tone, "sort": sort, "detail": detail, "title": title}


def _link(href) -> str:
    href = str(href or "")
    return href if href.startswith(("http://", "https://")) else ""


# ── building blocks ─────────────────────────────────────────────────
def stats(items: Iterable[tuple]) -> str:
    """[(label, value, tone[, note])] → a row of tiles."""
    tiles = []
    for item in items:
        label, value, tone = item[:3]
        note = item[3] if len(item) > 3 else ""
        shown = f"{value:,}" if isinstance(value, int) and not isinstance(value, bool) else value
        tiles.append(f'<div class="stat {_tone(tone)}"><span class="lbl">{esc(label)}</span>'
                     f'<b>{esc(shown)}</b>{f"<small>{esc(note)}</small>" if note else ""}</div>')
    return f'<div class="stats">{"".join(tiles)}</div>'


def bars(items: Iterable[tuple]) -> str:
    """[(label, count[, colour])] → horizontal bars, largest first. The
    colour belongs to the thing (a kind's palette index, a tone)."""
    items = sorted(items, key=lambda i: -i[1])
    top = max((i[1] for i in items), default=0) or 1
    rows = "".join(
        f'<div class="bar"><span class="bl" title="{esc(label)}">{_key(rest[0] if rest else None)}{esc(label)}</span>'
        f'<span class="bt"><i{_colour(rest[0] if rest else None)} style="width:{max(2.0, count * 100 / top):.1f}%"></i></span>'
        f'<b>{count:,}</b></div>'
        for label, count, *rest in items)
    return f'<div class="bars">{rows}</div>' if rows else '<p class="muted">Nothing to show.</p>'


def _key(colour) -> str:
    attrs = _colour(colour)
    return f'<i class="key"{attrs}></i>' if attrs.startswith(" data-") else ""


def kv(items: Iterable[tuple]) -> str:
    """[(label, value)] → a two-column list; a value may be a cell() (one
    with a colour is shown as a chip)."""
    rows = "".join(f"<dt>{esc(k)}</dt><dd>{_cell_html(v, 'chip' if _coloured(v) else 'text')}</dd>" for k, v in items)
    return f'<dl class="kv">{rows}</dl>'


def _coloured(value) -> bool:
    return isinstance(value, dict) and value.get("tone") not in (None, "") and not value.get("href")


def pre(text, label: str = "Copy") -> str:
    """Monospace text with a copy button."""
    return f'<div class="pre"><button class="copy" type="button" data-copy>{esc(label)}</button><pre>{esc(text)}</pre></div>'


def section(title, body: str, note="") -> str:
    """A card. `body` is HTML made by the helpers above."""
    return (f'<section class="card"><header><h2>{esc(title)}</h2>'
            f'{f"<p>{esc(note)}</p>" if note else ""}</header>{body}</section>')


def _cell_html(value, kind: str) -> str:
    data = value if isinstance(value, dict) else {"text": value}
    text, colour = data.get("text"), data.get("tone")
    if kind == "time":
        body = when(text) if isinstance(text, (int, float)) and not isinstance(text, bool) else esc(text)
    elif kind == "links":
        links = [(label, _link(href)) for label, href in (data.get("href") or [])]
        body = " ".join(f'<a href="{esc(h)}" target="_blank" rel="noopener noreferrer">{esc(label)}</a>'
                        for label, h in links if h) or '<span class="muted">–</span>'
    elif _link(data.get("href")):
        body = f'<a href="{esc(data["href"])}" target="_blank" rel="noopener noreferrer">{esc(text)}</a>'
    elif kind == "chip":
        attrs = _colour(colour)
        if attrs.startswith(" data-"):  # a kind or a stage: its colour, and a dot that carries it
            body = f'<span class="chip"{attrs}><i class="dot"></i>{esc(text)}</span>'
        else:
            body = f'<span class="chip {_tone(colour)}">{esc(text)}</span>'
    elif kind == "num" and isinstance(text, int) and not isinstance(text, bool):
        body = esc(f"{text:,}")
    else:
        body = esc(text)
    if data.get("detail"):
        body += f'<details><summary>details</summary><pre>{esc(data["detail"])}</pre></details>'
    return body


def table(columns: list[tuple[str, str]], rows: Iterable, *, search: str = "Search…", empty: str = "Nothing here.",
          facet: int | None = None, note: str = "", more: int = 0) -> str:
    """columns: [(label, kind)], kind: text | num | mono | time | chip | links.
    rows: lists of plain values or cell(). `facet`: the index of a column
    to filter by (one chip per value, shown from two values on). `more`:
    rows left out, said under the table."""
    head = "".join(f'<th data-kind="{esc(kind)}" tabindex="0" aria-sort="none" scope="col">{esc(label)}</th>'
                   for label, kind in columns)
    body, values, count = [], {}, 0
    for row in rows:
        count += 1
        tds = []
        for (label, kind), value in zip(columns, row, strict=False):
            data = value if isinstance(value, dict) else {"text": value}
            sort = data.get("sort")
            if sort is None and kind in ("num", "time"):
                sort = data.get("text") if isinstance(data.get("text"), (int, float)) else 0
            title = f' title="{esc(data["title"])}"' if data.get("title") else ""
            attrs = f' data-sort="{esc(sort)}"' if sort is not None else ""
            cls = f' class="{kind}"' if kind in ("num", "mono", "time") else ""
            tds.append(f'<td{cls}{attrs}{title} data-label="{esc(label)}">{_cell_html(data, kind)}</td>')
        facet_value = ""
        if facet is not None:
            data = row[facet] if isinstance(row[facet], dict) else {"text": row[facet]}
            facet_value = str(data.get("text"))
            values.setdefault(facet_value, data.get("tone"))
        body.append(f'<tr data-facet="{esc(facet_value)}">{"".join(tds)}</tr>')
    chips = "".join(f'<button class="chip" type="button" data-facet="{esc(v)}"{_chip_colour(c)} aria-pressed="true">'
                    f'{esc(v)}</button>' for v, c in values.items()) if len(values) > 1 else ""
    tools = (f'<div class="tools"><input type="search" placeholder="{esc(search)}" aria-label="{esc(search)}">'
             f'{chips}<span class="count" aria-live="polite"></span></div>') if search else ""
    tail = f'<p class="muted more">+{more:,} more not shown</p>' if more else ""
    return (f'<div class="tbl">{tools}{f"<p class=muted>{esc(note)}</p>" if note else ""}'
            f'<div class="scroll"><table><thead><tr>{head}</tr></thead><tbody>{"".join(body)}</tbody></table></div>'
            f'<p class="empty"{" hidden" if count else ""}>{esc(empty)}</p>{tail}</div>')


def _chip_colour(colour) -> str:
    attrs = _colour(colour)
    return f' data-tone="{_tone(colour)}"' if attrs.startswith(" class") else attrs


# ── the page ────────────────────────────────────────────────────────
def page(title, subtitle="", blocks: Iterable[str] = (), *, accent: str = "aurora", footer: str = "") -> str:
    a1, a2 = ACCENTS.get(accent, ACCENTS["aurora"])
    now = datetime.now(UTC).timestamp()
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><meta name="referrer" content="no-referrer">
<meta name="color-scheme" content="dark light"><title>{esc(title)}</title>
<style>:root{{--a1:{a1};--a2:{a2}}}{_CSS}</style></head>
<body><div class="glow" aria-hidden="true"></div><main>
<header class="top"><div><div class="kicker"><i></i>TeleBatch</div><h1>{esc(title)}</h1>
{f'<p class="sub">{esc(subtitle)}</p>' if subtitle else ''}
<p class="made">Made {when(now)}</p></div>
<button class="theme" id="theme" type="button" aria-label="Light or dark">◐</button></header>
{"".join(blocks)}
<footer>{esc(footer) + " · " if footer else ""}Shared from the TeleBatch dashboard · times in {esc(clock.name())}</footer>
</main><script>{SCRIPT}</script></body></html>"""


def text_report(title, lines: Iterable = (), facts: Iterable[tuple] = ()) -> str:
    """The plain-text version: a rule around the title, label/value facts,
    then the lines. NOT masked here: the caller masks it as a whole."""
    rule = "━" * 64
    out = [rule, f" {title}", rule]
    facts = list(facts)
    width = max((len(str(k)) for k, _ in facts), default=0)
    out += [f" {str(k).ljust(width)}   {v}" for k, v in facts]
    if facts:
        out.append("")
    out += [str(line).replace("\t", "    ") for line in lines]
    return "\n".join(out).rstrip() + "\n"


def message_page(title: str, text: str) -> str:
    """The small page for a missing, revoked or expired link (no script)."""
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow">'
            f'<meta name="color-scheme" content="dark light"><title>{escape(title)}</title><style>{_CSS}</style></head>'
            f'<body><main class="gone"><div class="kicker"><i></i>TeleBatch</div><h1>{escape(title)}</h1>'
            f'<p class="sub">{escape(text)}</p></main></body></html>')


_CSS = """
:root{--bg:#0b0b12;--card:#13131d;--raise:#1b1b28;--line:#262636;--text:#ececf4;--muted:#9a9ab0;
--ok:#34d399;--bad:#fb7185;--warn:#fbbf24;--info:#60a5fa;--vio:#c4b5fd;color-scheme:dark;
--k0:#6e6e85;--k1:#338ced;--k2:#e76624;--k3:#00a888;--k4:#d28e05;--k5:#e24d8b;--k6:#0aac23;--k7:#9887ef;--k8:#eb6263;--tint:70%}
@media (prefers-color-scheme:light){:root:not([data-theme=dark]){--bg:#f6f6fb;--card:#fff;--raise:#f0f0f7;--line:#e3e3ee;
--text:#16161f;--muted:#5f6070;--ok:#047857;--bad:#be123c;--warn:#b45309;--info:#1d4ed8;--vio:#6d28d9;color-scheme:light;
--k0:#8a8aa0;--k1:#257de0;--k2:#f47230;--k3:#00b894;--k4:#f2a600;--k5:#ee7fac;--k6:#008a17;--k7:#6a4ce2;--k8:#ec4647;--tint:50%}}
:root[data-theme=light]{--bg:#f6f6fb;--card:#fff;--raise:#f0f0f7;--line:#e3e3ee;--text:#16161f;--muted:#5f6070;
--ok:#047857;--bad:#be123c;--warn:#b45309;--info:#1d4ed8;--vio:#6d28d9;color-scheme:light;
--k0:#8a8aa0;--k1:#257de0;--k2:#f47230;--k3:#00b894;--k4:#f2a600;--k5:#ee7fac;--k6:#008a17;--k7:#6a4ce2;--k8:#ec4647;--tint:50%}
[data-k="0"]{--st:var(--k0)}[data-k="1"]{--st:var(--k1)}[data-k="2"]{--st:var(--k2)}[data-k="3"]{--st:var(--k3)}
[data-k="4"]{--st:var(--k4)}[data-k="5"]{--st:var(--k5)}[data-k="6"]{--st:var(--k6)}[data-k="7"]{--st:var(--k7)}[data-k="8"]{--st:var(--k8)}
[data-stage=queued],[data-stage=preparing]{--st:var(--k0)}[data-stage=downloading]{--st:var(--k1)}[data-stage=processing]{--st:var(--k3)}
[data-stage=retrying]{--st:var(--k4)}[data-stage=waiting]{--st:var(--k5)}[data-stage=uploading]{--st:var(--k7)}
*{box-sizing:border-box}html,body{margin:0;background:var(--bg);color:var(--text)}
body{font:15px/1.55 ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,"Noto Sans",sans-serif;-webkit-font-smoothing:antialiased}
.glow{position:fixed;inset:-30vh -10vw auto;height:70vh;pointer-events:none;z-index:0;opacity:.3;
background:radial-gradient(40% 50% at 20% 30%,var(--a1),transparent 70%),radial-gradient(35% 45% at 80% 20%,var(--a2),transparent 70%);filter:blur(60px)}
main{position:relative;z-index:1;max-width:1180px;margin:0 auto;padding:28px 16px 40px}
main.gone{max-width:560px;padding-top:18vh;text-align:center}main.gone .kicker{justify-content:center}
.top{display:flex;justify-content:space-between;gap:16px;align-items:flex-start;margin-bottom:22px}
.kicker{display:flex;align-items:center;gap:8px;font-size:12px;font-weight:700;letter-spacing:.12em;text-transform:uppercase;color:var(--muted)}
.kicker i{width:18px;height:18px;border-radius:6px;background:linear-gradient(135deg,var(--a1),var(--a2))}
h1{margin:8px 0 4px;font-size:clamp(24px,4vw,36px);letter-spacing:-.03em;line-height:1.15;overflow-wrap:anywhere}
h2{margin:0;font-size:17px;letter-spacing:-.01em}
.sub{margin:0;color:var(--muted);font-size:15px;overflow-wrap:anywhere}.made{margin:8px 0 0;font-size:12.5px;color:var(--muted)}
.theme{flex:none;width:40px;height:40px;border-radius:12px;border:1px solid var(--line);background:var(--card);color:var(--text);font-size:18px;cursor:pointer}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:16px}
.stat{padding:14px 16px;border-radius:18px;background:var(--card);border:1px solid var(--line);display:flex;flex-direction:column;gap:2px;min-width:0}
.stat .lbl{font-size:11.5px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--muted)}
.stat b{font-size:28px;letter-spacing:-.03em;line-height:1.2;overflow-wrap:anywhere}.stat small{color:var(--muted);font-size:12.5px}
.stat.ok b{color:var(--ok)}.stat.bad b{color:var(--bad)}.stat.warn b{color:var(--warn)}.stat.info b{color:var(--info)}.stat.vio b{color:var(--vio)}
.card{background:var(--card);border:1px solid var(--line);border-radius:22px;padding:18px;margin-bottom:16px;min-width:0}
.card header{margin-bottom:12px}.card header p{margin:4px 0 0;color:var(--muted);font-size:13.5px}
.muted{color:var(--muted)}.empty{color:var(--muted);text-align:center;padding:26px 0;margin:0}.more{margin:10px 0 0;font-size:13px}
.bars{display:grid;gap:8px}.bar{display:grid;grid-template-columns:minmax(0,38%) 1fr auto;gap:12px;align-items:center;font-size:14px}
.bl{display:flex;align-items:center;gap:8px;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.bt{height:10px;border-radius:99px;background:var(--raise);overflow:hidden}
.bt i{display:block;height:100%;border-radius:inherit;background:linear-gradient(90deg,var(--a1),var(--a2))}
.bt i[data-k],.bt i[data-stage]{background:var(--st)}
.bt i.bad{background:var(--bad)}.bt i.ok{background:var(--ok)}.bt i.warn{background:var(--warn)}.bt i.info{background:var(--info)}.bt i.vio{background:var(--vio)}
.key{width:10px;height:10px;border-radius:3px;background:var(--st);flex:none}
.kv{display:grid;grid-template-columns:minmax(120px,max-content) 1fr;gap:8px 18px;margin:0 0 14px}.kv dt{color:var(--muted)}.kv dd{margin:0;overflow-wrap:anywhere}
.pre{position:relative;margin-top:10px}.pre pre,td pre{margin:0;padding:14px;border-radius:14px;background:var(--raise);overflow:auto;max-height:420px;
font:12.5px/1.6 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;white-space:pre-wrap;overflow-wrap:anywhere}
.copy{position:absolute;top:8px;right:8px;border:1px solid var(--line);background:var(--card);color:var(--text);border-radius:9px;padding:4px 10px;font-size:12px;cursor:pointer}
.tools{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:12px}
.tools input{flex:1 1 220px;min-width:0;height:40px;padding:0 14px;border-radius:12px;border:1px solid var(--line);background:var(--raise);color:var(--text);font:inherit}
.tools input:focus,th:focus-visible,button:focus-visible{outline:2px solid var(--a1);outline-offset:1px}.count{margin-left:auto;color:var(--muted);font-size:13px}
.chip{display:inline-flex;align-items:center;gap:6px;height:26px;padding:0 10px;border-radius:99px;border:1px solid var(--line);background:var(--raise);
font-size:12.5px;font-weight:600;color:var(--text);white-space:nowrap}
.chip.ok,.chip[data-tone=ok]{color:var(--ok)}.chip.bad,.chip[data-tone=bad]{color:var(--bad)}.chip.warn,.chip[data-tone=warn]{color:var(--warn)}
.chip.info,.chip[data-tone=info]{color:var(--info)}.chip.vio,.chip[data-tone=vio]{color:var(--vio)}
.chip[data-k],.chip[data-stage]{color:color-mix(in srgb,var(--st) var(--tint),var(--text));border-color:color-mix(in srgb,var(--st) 38%,transparent);
background:color-mix(in srgb,var(--st) 13%,var(--raise))}
.chip .dot{width:7px;height:7px;border-radius:50%;background:var(--st);flex:none}
button.chip{cursor:pointer;font:inherit;font-size:12.5px;font-weight:600}button.chip[aria-pressed=false]{opacity:.4;text-decoration:line-through}
.scroll{overflow:auto;border-radius:14px;border:1px solid var(--line);max-height:75vh}
table{width:100%;border-collapse:collapse;font-size:14px}
th{position:sticky;top:0;z-index:1;background:var(--raise);text-align:left;font-size:12px;letter-spacing:.06em;text-transform:uppercase;
color:var(--muted);padding:10px 12px;cursor:pointer;user-select:none;white-space:nowrap}
th[aria-sort=ascending]::after{content:" ↑"}th[aria-sort=descending]::after{content:" ↓"}
td{padding:9px 12px;border-top:1px solid var(--line);vertical-align:top;overflow-wrap:anywhere}
td.num,td.time{white-space:nowrap;font-variant-numeric:tabular-nums}td.num{text-align:right}
td.mono{font:12.5px/1.55 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;white-space:pre-wrap}
tbody tr:hover{background:color-mix(in srgb,var(--raise) 70%,transparent)}
a{color:color-mix(in srgb,var(--a2) 75%,var(--text));text-decoration:none;font-weight:600}a:hover{text-decoration:underline}
details summary{cursor:pointer;color:var(--muted);font-size:12.5px;margin-top:4px}details pre{margin-top:6px}
footer{margin-top:28px;text-align:center;color:var(--muted);font-size:12.5px}
@media (max-width:640px){.top{margin-bottom:16px}.card{padding:14px;border-radius:18px}.stat b{font-size:22px}
.scroll{max-height:none;border:0}thead{display:none}table,tbody,tr,td{display:block;width:100%}
tr{padding:10px 12px;border:1px solid var(--line);border-radius:14px;margin-bottom:10px;background:var(--card)}
td{border:0;padding:3px 0;text-align:left!important;white-space:normal!important}
td::before{content:attr(data-label);display:block;font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--muted)}
.bar{grid-template-columns:1fr auto}.bt{grid-column:1/-1;grid-row:2}.kv{grid-template-columns:1fr}.kv dd{margin-bottom:6px}}
@media print{.glow,.theme,.tools,.copy{display:none}body{background:#fff;color:#000}.card,.stat{break-inside:avoid}.scroll{max-height:none}}
@media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
"""

# ONE constant script: the page's CSP allows it by its hash, and nothing else.
# It never touches storage (the sandbox gives the page an opaque origin,
# where localStorage throws) and keeps each row's text ON the row, so a sort
# can't make the search hide the wrong rows.
SCRIPT = r"""
(() => {
  const root = document.documentElement, dark = matchMedia('(prefers-color-scheme: dark)');
  const theme = document.getElementById('theme');
  if (theme) theme.addEventListener('click', () => {
    const now = root.dataset.theme || (dark.matches ? 'dark' : 'light');
    root.dataset.theme = now === 'dark' ? 'light' : 'dark';
  });
  async function copy(text, btn) {
    let ok = false;
    try { await navigator.clipboard.writeText(text); ok = true; } catch (e) {
      const a = document.createElement('textarea');
      a.value = text; a.readOnly = true; a.style.cssText = 'position:fixed;left:0;top:0;opacity:0';
      document.body.append(a); a.select();
      try { ok = document.execCommand('copy'); } catch (x) { ok = false; }
      a.remove();
    }
    clearTimeout(btn._t);
    btn.dataset.label = btn.dataset.label || btn.textContent;
    btn.textContent = ok ? 'Copied ✓' : 'Select and copy';
    btn._t = setTimeout(() => { btn.textContent = btn.dataset.label; }, 1600);
  }
  document.addEventListener('click', e => {
    const b = e.target.closest && e.target.closest('[data-copy]');
    if (b) copy(b.parentElement.querySelector('pre').textContent, b);
  });
  const count = n => n.toLocaleString();
  document.querySelectorAll('.tbl').forEach(box => {
    const body = box.querySelector('tbody'), rows = [...body.rows], input = box.querySelector('input'),
          counter = box.querySelector('.count'), empty = box.querySelector('.empty'),
          chips = [...box.querySelectorAll('button[data-facet]')], text = new WeakMap();
    rows.forEach(r => text.set(r, r.textContent.toLowerCase()));
    function apply() {
      const q = input ? input.value.trim().toLowerCase() : '';
      const off = new Set(chips.filter(c => c.getAttribute('aria-pressed') === 'false').map(c => c.dataset.facet));
      let shown = 0;
      for (const r of rows) {
        const on = (!q || text.get(r).includes(q)) && !off.has(r.dataset.facet);
        r.hidden = !on; shown += on;
      }
      if (counter) counter.textContent = shown === rows.length ? `${count(rows.length)} rows` : `${count(shown)} of ${count(rows.length)}`;
      if (empty) empty.hidden = shown > 0;
    }
    let t = 0;
    if (input) input.addEventListener('input', () => { clearTimeout(t); t = setTimeout(apply, 120); });
    chips.forEach(c => c.addEventListener('click', () => {
      c.setAttribute('aria-pressed', c.getAttribute('aria-pressed') === 'false' ? 'true' : 'false'); apply();
    }));
    const heads = [...box.querySelectorAll('th')];
    heads.forEach((th, col) => {
      const sort = () => {
        const asc = th.getAttribute('aria-sort') !== 'ascending', kind = th.dataset.kind;
        const numeric = kind === 'num' || kind === 'time';
        heads.forEach(h => h.setAttribute('aria-sort', 'none'));
        th.setAttribute('aria-sort', asc ? 'ascending' : 'descending');
        const key = r => {
          const c = r.cells[col], v = c ? (c.dataset.sort ?? c.textContent) : '';
          return numeric ? parseFloat(v) || 0 : String(v).toLowerCase();
        };
        rows.sort((a, b) => { const x = key(a), y = key(b); return (x > y ? 1 : x < y ? -1 : 0) * (asc ? 1 : -1); });
        body.append(...rows);
      };
      th.addEventListener('click', sort);
      th.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); sort(); } });
    });
    apply();
  });
})();
"""
SCRIPT_HASH = "sha256-" + base64.b64encode(hashlib.sha256(SCRIPT.encode()).digest()).decode()
