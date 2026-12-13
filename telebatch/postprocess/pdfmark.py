"""Write a text watermark on every page of a PDF, without re-rendering it.

The pages' own content is not touched or recompressed: each page gets one
small extra drawing (a shared form per page size) on top of it. So quality
and searchability stay, the file grows by a few KB, and even a 1,000-page
book takes about a second and little memory (qpdf reads it lazily).

Needs pikepdf (optional: `pip install -r requirements-pdf.txt`). It is
imported only when a PDF is marked, so the bot pays nothing for it while the
watermark is off. Standalone apart from `Skipped`; blocking: run it in a
thread (`utils.aio.in_thread`).
"""
from __future__ import annotations

import importlib.util
import math
import os
import re

from telebatch.postprocess import Skipped

STYLES = ("diagonal", "center", "tiled", "bottom", "top", "corner")
COLORS = {"gray": (0.35, 0.35, 0.35), "black": (0, 0, 0), "red": (0.8, 0.05, 0.05),
          "blue": (0.08, 0.25, 0.75)}
MAX_TEXT = 80

# Advance widths of Helvetica-Bold for " " to "~" (1/1000 em). It is one of
# the 14 fonts every PDF reader has, so nothing needs to be embedded.
_WIDTHS = dict(zip(range(32, 127), (
    278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278, 278,
    556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 333, 333, 584, 584, 584, 611,
    975, 722, 722, 722, 722, 667, 611, 778, 722, 278, 556, 722, 611, 833, 722, 778,
    667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 333, 278, 333, 584, 556,
    333, 556, 611, 556, 611, 556, 333, 611, 611, 278, 278, 556, 278, 889, 611, 611,
    611, 611, 389, 556, 333, 611, 556, 778, 556, 556, 500, 389, 280, 389, 584), strict=True))
_MAX_TILES = 300
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def available() -> bool:
    """Is pikepdf installed? Without importing it."""
    return importlib.util.find_spec("pikepdf") is not None


def check_text(text: str) -> str:
    """The text as it will be stored, or ValueError with a message for people.

    The built-in font writes Windows-1252 (Latin letters, digits, common
    symbols). Anything else must be refused when the setting is saved, not
    fail later on every PDF."""
    if not isinstance(text, str):
        raise ValueError("text is needed")
    text = text.strip()
    if len(text) > MAX_TEXT:
        raise ValueError(f"at most {MAX_TEXT} characters")
    if _CONTROL.search(text):
        raise ValueError("line breaks and control characters are not allowed")
    for char in text:
        try:
            char.encode("cp1252")
        except UnicodeEncodeError:
            raise ValueError(f"Latin letters, digits and common symbols only; the PDF font has no {char!r}") from None
    return text


def is_pdf(path) -> bool:
    """By content: some "pdf" downloads are really a .docx or an error page."""
    try:
        with open(path, "rb") as f:
            return b"%PDF-" in f.read(1024)
    except OSError:
        return False


def text_width(raw: bytes) -> float:
    """Width of cp1252 bytes at 1 pt."""
    return sum(_WIDTHS.get(byte, 556) for byte in raw) / 1000


def _draw(raw: bytes, size: float, angle: float, x: float, y: float) -> str:
    """Text centred on (x, y), turned by `angle` (radians)."""
    cos, sin = math.cos(angle), math.sin(angle)
    half, drop = text_width(raw) * size / 2, size * 0.35
    tx = x - half * cos + drop * sin
    ty = y - half * sin - drop * cos
    return (f"BT /F {size:.2f} Tf {cos:.5f} {sin:.5f} {-sin:.5f} {cos:.5f} {tx:.2f} {ty:.2f} Tm "
            f"<{raw.hex()}> Tj ET\n")


def _content(raw: bytes, style: str, scale: float, w: float, h: float) -> str:
    """Drawing commands for a page that is w x h as the reader sees it.
    The dashboard's preview (web/static/js/watermark.js) does the same sums."""
    unit = max(text_width(raw), 0.1)
    short = min(w, h)
    if style in ("bottom", "top", "corner"):
        size = min(max(6.0, short * 0.024 * scale), w * 0.92 / unit)
        edge = max(size * 0.9, h * 0.018)
        x = w - edge - unit * size / 2 if style == "corner" else w / 2
        return _draw(raw, size, 0, max(x, w / 2), h - edge if style == "top" else edge)
    if style == "center":
        size = max(6.0, min(w * 0.6 * scale / unit, short * 0.16 * scale, w * 0.92 / unit))
        return _draw(raw, size, 0, w / 2, h / 2)
    if style == "tiled":
        size = min(max(6.0, short * 0.04 * scale), short * 0.8 / unit)
        step_x, step_y = max(unit * size + size * 3, short * 0.2), max(size * 5, short * 0.14)
        while (w / step_x + 2) * (h / step_y + 2) > _MAX_TILES:
            step_x, step_y = step_x * 1.25, step_y * 1.25
        out, row, y = [], 0, step_y / 2
        while y < h + step_y / 2:
            x = step_x / 2 - (step_x / 2 if row % 2 else 0)
            while x < w + step_x / 2:
                out.append(_draw(raw, size, math.radians(30), x, y))
                x += step_x
            y, row = y + step_y, row + 1
        return "".join(out)
    diagonal = math.hypot(w, h)
    # 0.8: a thick line of text needs room at the corners for its height too
    size = max(6.0, min(diagonal * 0.6 * scale / unit, short * 0.16 * scale, diagonal * 0.8 / unit))
    return _draw(raw, size, math.atan2(h, w), w / 2, h / 2)


def _inherited(obj, key):
    """A page attribute, which may sit on one of its parents."""
    from pikepdf import Name
    for _ in range(64):
        if key in obj:
            return obj[key]
        if Name.Parent not in obj:
            return None
        obj = obj[Name.Parent]
    return None


def _geometry(page):
    """(matrix from what the reader sees to page space, width, height)."""
    from pikepdf import Name
    box = [float(v) for v in page.cropbox]
    x0, x1 = sorted((box[0], box[2]))
    y0, y1 = sorted((box[1], box[3]))
    turn = _inherited(page.obj, Name.Rotate)
    turn = int(turn) % 360 if turn is not None else 0
    w, h = x1 - x0, y1 - y0
    if turn == 90:
        return (0, 1, -1, 0, x1, y0), h, w
    if turn == 180:
        return (-1, 0, 0, -1, x1, y1), w, h
    if turn == 270:
        return (0, -1, 1, 0, x0, y1), h, w
    return (1, 0, 0, 1, x0, y0), w, h


def _add_form(page, name, form) -> None:
    """Make `form` usable on this page as /name, keeping what it has."""
    from pikepdf import Dictionary, Name
    resources = page.obj.get(Name.Resources)
    if resources is None:
        inherited = _inherited(page.obj, Name.Resources)
        # Own copy: without one the page would lose its inherited fonts.
        resources = Dictionary(dict(inherited.items())) if inherited is not None else Dictionary()
        page.obj[Name.Resources] = resources
        resources = page.obj[Name.Resources]
    forms = resources.get(Name.XObject)
    if forms is None:
        resources[Name.XObject] = Dictionary()
        forms = resources[Name.XObject]
    forms[name] = form


def watermark_pdf(path, text: str, style: str = "diagonal", opacity: int = 20, size: int = 100,
                  color: str = "gray") -> int:
    """Mark every page of the file in place and return their number.

    Raises Skipped when the PDF should stay as it is, anything else when it
    could not be read or written. Either way the original is intact: the
    result is written beside it, checked, and only then moved over it.
    """
    raw = text.encode("cp1252")
    if not raw.strip():
        raise Skipped("no text")
    if style not in STYLES or color not in COLORS:
        raise ValueError(f"unknown style {style} / {color}")
    try:
        import pikepdf
        from pikepdf import Array, Dictionary, Name
    except ImportError:
        raise Skipped("pikepdf is not installed") from None
    scale, alpha = size / 100, max(0.01, min(opacity / 100, 1.0))
    temp = f"{path}.wm"
    try:
        try:
            pdf = pikepdf.open(path)
        except pikepdf.PasswordError:
            raise Skipped("password protected") from None
        with pdf:
            signature = _inherited(pdf.Root, Name.AcroForm)
            if signature is not None and int(signature.get(Name.SigFlags, 0)) & 1:
                raise Skipped("digitally signed")  # marking would break the signature
            font = pdf.make_indirect(Dictionary(
                Type=Name.Font, Subtype=Name.Type1, BaseFont=Name("/Helvetica-Bold"),
                Encoding=Name.WinAnsiEncoding))
            state = pdf.make_indirect(Dictionary(Type=Name.ExtGState, ca=alpha, CA=alpha))
            save = pdf.make_indirect(pdf.make_stream(b"q\n"))
            forms, ends, done = {}, {}, set()
            for page in pdf.pages:
                if page.obj.objgen in done:
                    continue  # the same page listed twice
                done.add(page.obj.objgen)
                matrix, w, h = _geometry(page)
                if w < 20 or h < 20:
                    continue
                key = (round(w), round(h))
                name = Name(f"/TbMark{key[0]}x{key[1]}")
                if key not in forms:
                    fill = " ".join(f"{v:g}" for v in COLORS[color])
                    drawing = f"q /G gs {fill} rg\n{_content(raw, style, scale, w, h)}Q\n"
                    form = pdf.make_stream(drawing.encode("ascii"))
                    form[Name.Type], form[Name.Subtype] = Name.XObject, Name.Form
                    form[Name.BBox] = Array([0, 0, round(w, 2), round(h, 2)])
                    form[Name.Resources] = Dictionary(Font=Dictionary(F=font), ExtGState=Dictionary(G=state))
                    forms[key] = pdf.make_indirect(form)
                _add_form(page, name, forms[key])
                end = (name, matrix)
                if end not in ends:
                    numbers = " ".join(f"{v:.3f}" for v in matrix)
                    ends[end] = pdf.make_indirect(pdf.make_stream(
                        f"\nQ\nq {numbers} cm {name} Do Q\n".encode("ascii")))
                # q … Q around the page's own content: whatever state it
                # leaves behind must not move or recolour the mark.
                old = page.obj.get(Name.Contents)
                parts = [] if old is None else list(old) if isinstance(old, Array) else [old]
                page.obj[Name.Contents] = Array([save, *parts, ends[end]])
            count = len(done)
            if pdf.is_encrypted:
                # An owner password only: it keeps its encryption and permissions.
                pdf.save(temp, fix_metadata_version=False, encryption=True)
            else:
                # Streams are copied as they are, nothing is recompressed.
                pdf.save(temp, fix_metadata_version=False,
                         stream_decode_level=pikepdf.StreamDecodeLevel.none)
        with pikepdf.open(temp) as check:
            if len(check.pages) < 1:
                raise ValueError("the marked file has no pages")
        if not os.path.exists(path):
            raise Skipped("cancelled meanwhile")  # its folder was removed while we worked
        os.replace(temp, path)
        return count
    finally:
        if os.path.exists(temp):
            try:
                os.remove(temp)
            except OSError:
                pass
