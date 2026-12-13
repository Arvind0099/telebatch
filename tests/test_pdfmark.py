"""The PDF watermark on PDFs made here: plain, rotated, cropped, inherited
resources, shared pages, unbalanced content, encrypted, broken, large.

Most tests need pikepdf (requirements-pdf.txt, part of requirements-dev.txt)
and are skipped without it; the arithmetic and the text checks run anyway.
Set PDFMARK_OUT=some/folder to keep the marked samples for a look.
"""
import hashlib
import os
import re
import shutil
import time
from pathlib import Path

import pytest

from telebatch.postprocess import Skipped
from telebatch.postprocess import pdfmark as pm

try:
    import pikepdf
    from pikepdf import Array, Dictionary, Name
except ImportError:
    pikepdf = None
needs_pikepdf = pytest.mark.skipif(pikepdf is None, reason="needs pikepdf (pip install -r requirements-pdf.txt)")

TEXT = "@Test_Mark 2026"


@pytest.fixture
def make(tmp_path):
    def make(name, pages=1, box=(612, 792), rotate=0, crop=None, inherit=False, content=None, **save):
        pdf = pikepdf.new()
        font = pdf.make_indirect(Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica))
        for i in range(pages):
            page = pdf.add_blank_page(page_size=box)
            page.obj.Contents = pdf.make_stream(content or page_content(f"{name} p{i + 1}"))
            if rotate and not inherit:
                page.obj.Rotate = rotate
            if crop:
                page.obj.CropBox = Array(crop)
            if inherit:
                del page.obj[Name.Resources]
            else:
                page.obj.Resources = Dictionary(Font=Dictionary(F1=font))
        if inherit:
            pdf.Root.Pages.Resources = Dictionary(Font=Dictionary(F1=font))
            pdf.Root.Pages.Rotate = rotate
        path = str(tmp_path / f"{name}.pdf")
        pdf.save(path, **save)
        return path
    return make


def page_content(label):
    return (f"0.9 0.95 1 rg 20 20 200 100 re f 0 g BT /F1 24 Tf 60 400 Td ({label}) Tj ET "
            f"BT /F1 11 Tf 60 360 Td (The page's own text stays selectable.) Tj ET").encode()


def texts(path, password=""):
    """Per page: (raw content of the page, names of the marks used, the drawing)."""
    out = []
    with pikepdf.open(path, password=password) as pdf:
        for page in pdf.pages:
            parts = page.obj.Contents
            parts = list(parts) if isinstance(parts, Array) else [parts]
            raw = b"".join(p.read_bytes() for p in parts)
            marks = [k for k in (page.obj.Resources.get(Name.XObject) or {}).keys() if k.startswith("/TbMark")] \
                if Name.Resources in page.obj else []
            drawing = page.obj.Resources.XObject[marks[0]].read_bytes() if marks else b""
            out.append((raw, marks, drawing))
    return out


def has_text(drawing, text=TEXT):
    return text.encode("cp1252").hex().encode() in drawing


def keep(path, label):
    if out := os.environ.get("PDFMARK_OUT"):
        os.makedirs(out, exist_ok=True)
        shutil.copyfile(path, os.path.join(out, label + ".pdf"))


@needs_pikepdf
def test_all_styles_and_colours(make):
    for style in pm.STYLES:
        path = make(f"plain_{style}", pages=3)
        before = texts(path)
        assert pm.watermark_pdf(path, TEXT, style, 20, 100) == 3
        for (raw0, _, _), (raw, marks, drawing) in zip(before, texts(path), strict=True):
            assert len(marks) == 1 and has_text(drawing), style
            assert raw0 in raw and raw.startswith(b"q\n") and raw.rstrip().endswith(b"Do Q")
        keep(path, f"style_{style}")
    for color, rgb in pm.COLORS.items():
        path = make(f"color_{color}")
        pm.watermark_pdf(path, TEXT, "corner", 80, 100, color)
        assert " ".join(f"{v:g}" for v in rgb).encode() + b" rg" in texts(path)[0][2]
        keep(path, f"color_{color}")
    for wrong in ({"style": "sideways"}, {"color": "pink"}):
        with pytest.raises(ValueError):
            pm.watermark_pdf(make("wrong"), TEXT, **wrong)


@needs_pikepdf
@pytest.mark.parametrize("rotate", [0, 90, 180, 270])
@pytest.mark.parametrize("inherit", [False, True])
def test_the_mark_lands_where_the_reader_looks(make, rotate, inherit):
    path = make(f"rot{rotate}{'_inh' if inherit else ''}", rotate=rotate, inherit=inherit)
    pm.watermark_pdf(path, TEXT, "bottom", 60, 150)
    raw, marks, drawing = texts(path)[0]
    m = [float(v) for v in re.search(rb"q ([-\d. ]+) cm /TbMark", raw).group(1).split()]
    tx, ty = [float(v) for v in re.search(rb"([-\d.]+) ([-\d.]+) Tm", drawing).groups()]
    x, y = m[0] * tx + m[2] * ty + m[4], m[1] * tx + m[3] * ty + m[5]
    seen = {0: (x, y), 90: (y, 612 - x), 180: (612 - x, 792 - y), 270: (792 - y, x)}[rotate]
    width = 792 if rotate in (90, 270) else 612
    assert 0 < seen[1] < 40 and 0 < seen[0] < width / 2, (rotate, seen)
    assert marks == [f"/TbMark{width}x{612 if width == 792 else 792}"]
    if inherit:
        with pikepdf.open(path) as pdf:  # the page must keep its inherited font
            assert Name.F1 in pdf.pages[0].obj.Resources.Font
    keep(path, f"rotate_{rotate}{'_inherited' if inherit else ''}")


@needs_pikepdf
def test_cropped_and_reversed_boxes(make):
    path = make("cropped", crop=(100, 200, 500, 700))
    pm.watermark_pdf(path, TEXT, "bottom", 60, 100)
    raw, marks, _ = texts(path)[0]
    assert marks == ["/TbMark400x500"] and b"1.000 0.000 0.000 1.000 100.000 200.000 cm" in raw
    path = make("flipped_box", crop=(500, 700, 100, 200))
    pm.watermark_pdf(path, TEXT, "diagonal", 20, 100)
    assert texts(path)[0][1] == ["/TbMark400x500"]


def test_text_always_fits():
    for text in ("X", TEXT, "A very long watermark text that somebody really wants on every page, 80 chars!!!"):
        for box in ((612, 792), (200, 800), (1600, 900), (60, 60), (3000, 3000)):
            for style in pm.STYLES:
                for size in (25, 100, 200):
                    drawing = pm._content(text.encode("cp1252"), style, size / 100, *box)
                    runs = re.findall(r"/F ([\d.]+) Tf ([-\d.]+) ([-\d.]+) [-\d.]+ [-\d.]+ ([-\d.]+) ([-\d.]+) Tm", drawing)
                    assert runs and len(runs) <= 700, (style, box, len(runs))
                    if style != "tiled":
                        fs, c, s, x, y = map(float, runs[0])
                        length = pm.text_width(text.encode("cp1252")) * fs
                        if fs > 6.01:  # at the minimum size it may run over a tiny page
                            ex, ey = x + length * c, y + length * s
                            assert -2 <= x and ex <= box[0] + 2 and -2 <= y and ey <= box[1] + 2, (style, box, size, text)


@needs_pikepdf
def test_awkward_files(make, tmp_path):
    # content that leaves the graphics state shifted and coloured
    path = make("unbalanced", content=page_content("unbalanced") + b" q 0.2 0 0 0.2 300 300 cm 1 0 0 rg")
    pm.watermark_pdf(path, TEXT, "diagonal", 30, 100)
    keep(path, "unbalanced")
    # no /Contents at all, no /Resources anywhere
    pdf = pikepdf.new()
    pdf.add_blank_page()
    del pdf.pages[0].obj[Name.Resources]
    if Name.Contents in pdf.pages[0].obj:
        del pdf.pages[0].obj[Name.Contents]
    path = str(tmp_path / "bare.pdf")
    pdf.save(path)
    assert pm.watermark_pdf(path, TEXT) == 1 and has_text(texts(path)[0][2])
    # content given as an array, XObject dictionary shared between two pages
    pdf = pikepdf.new()
    shared = pdf.make_indirect(Dictionary(XObject=Dictionary()))
    for i in range(2):
        page = pdf.add_blank_page(page_size=(612, 792) if i else (792, 612))
        page.obj.Resources = shared
        page.obj.Contents = Array([pdf.make_stream(b"q "), pdf.make_stream(b" Q")])
    path = str(tmp_path / "shared.pdf")
    pdf.save(path)
    assert pm.watermark_pdf(path, TEXT) == 2
    with pikepdf.open(path) as pdf:
        for page in pdf.pages:
            assert len([k for k in page.obj.Resources.XObject.keys() if k.startswith("/TbMark")]) == 2
    # the same page object listed twice must not be marked twice
    path = make("dup")
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.Root.Pages.Kids.append(pdf.pages[0].obj)
        pdf.Root.Pages.Count = 2
        pdf.save(path)
    pm.watermark_pdf(path, TEXT)
    for raw, _, _ in texts(path):
        assert raw.count(b"/TbMark") == 1


def unchanged(path, exc):
    before = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    with pytest.raises(exc):
        pm.watermark_pdf(path, TEXT)
    assert hashlib.sha256(Path(path).read_bytes()).hexdigest() == before
    assert not os.path.exists(path + ".wm"), "temp file left behind"


@needs_pikepdf
def test_locked_signed_and_broken_files_are_left_alone(make, tmp_path):
    unchanged(make("locked", encryption=pikepdf.Encryption(user="u", owner="o")), Skipped)
    signed = make("signed")
    with pikepdf.open(signed, allow_overwriting_input=True) as pdf:
        pdf.Root.AcroForm = Dictionary(SigFlags=3, Fields=Array([]))
        pdf.save(signed)
    unchanged(signed, Skipped)
    whole = Path(make("whole")).read_bytes()
    for name, data in (("html", b"<html>404</html>"), ("empty", b""), ("cut", whole[:150])):
        path = str(tmp_path / f"{name}.pdf")
        Path(path).write_bytes(data)
        unchanged(path, Exception)
    assert not pm.is_pdf(tmp_path / "html.pdf") and not pm.is_pdf(tmp_path / "nope.pdf")
    assert pm.is_pdf(make("yes"))
    for bad in ("   ", ""):
        with pytest.raises(Skipped):
            pm.watermark_pdf(make("b"), bad)


@needs_pikepdf
def test_owner_restrictions_survive(make):
    path = make("restricted", encryption=pikepdf.Encryption(user="", owner="o",
                                                             allow=pikepdf.Permissions(print_highres=False)))
    assert pm.watermark_pdf(path, TEXT) == 1
    with pikepdf.open(path) as pdf:
        assert pdf.is_encrypted and pdf.allow.print_highres is False
    assert has_text(texts(path)[0][2])


@needs_pikepdf
def test_special_text(make):
    for text in ("(a) \\ <b> % [c]", "100% © Ünïcödé €", "a" * 80, "•–— test"):
        path = make("sp")
        pm.watermark_pdf(path, text)
        assert has_text(texts(path)[0][2], text)
    with pytest.raises(UnicodeEncodeError):  # the setting refuses it before it gets here
        pm.watermark_pdf(make("hindi"), "हिंदी")


def test_check_text_refuses_what_the_font_cannot_write():
    assert pm.check_text("  © 2026 Ünïcödé €  ") == "© 2026 Ünïcödé €"
    assert pm.check_text("") == ""
    for bad, why in (("हिंदी", "Latin"), ("a" * 81, "80"), ("two\nlines", "line breaks"), (None, "text")):
        with pytest.raises(ValueError, match=why):
            pm.check_text(bad)


@needs_pikepdf
def test_a_big_book_is_quick_and_grows_little(make):
    path = make("big", pages=1200)
    start, size = time.perf_counter(), os.path.getsize(path)
    assert pm.watermark_pdf(path, TEXT, "tiled") == 1200
    took, grew = time.perf_counter() - start, os.path.getsize(path) - size
    assert took < 20 and grew < 1200 * 400 + 40000, (took, grew)
