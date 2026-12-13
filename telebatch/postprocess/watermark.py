"""The built-in processor: a text watermark on every page of downloaded PDFs
(pdfmark.py does the work). Off by default; PDF_MARK_* or /watermark."""
from __future__ import annotations

import logging
import time

from telebatch.postprocess import ProcessContext, Processor, Skipped, pdfmark
from telebatch.utils.aio import in_thread

LOG = logging.getLogger("telebatch.postprocess")


class PdfWatermark(Processor):
    name = "pdf-watermark"
    phase = "Watermarking"

    def __init__(self) -> None:
        self._warned = False

    async def applies(self, ctx: ProcessContext) -> bool:
        o = ctx.options
        if not o.get("pdf_mark_enabled") or not str(o.get("pdf_mark_text") or "").strip():
            return False
        if ctx.fetched.kind == "video":
            return False
        if not pdfmark.available():
            if not self._warned:  # once: every PDF would say it again
                self._warned = True
                LOG.warning("The PDF watermark is on, but pikepdf is not installed: PDFs are uploaded "
                            "without it. Install it with: pip install -r requirements-pdf.txt")
            return False
        # By content: a "PDF" link sometimes gives a .docx or an HTML error page.
        return await in_thread(pdfmark.is_pdf, ctx.path)

    async def run(self, ctx: ProcessContext) -> None:
        o = ctx.options
        started = time.monotonic()
        try:
            pages = await in_thread(pdfmark.watermark_pdf, str(ctx.path), o["pdf_mark_text"], o["pdf_mark_style"],
                                    o["pdf_mark_opacity"], o["pdf_mark_size"], o["pdf_mark_color"])
        except UnicodeEncodeError:
            raise Skipped("the watermark text has letters the PDF font does not have") from None
        LOG.info("Watermark on %d page(s) of %s (%.1fs)", pages, ctx.job.title, time.monotonic() - started)
