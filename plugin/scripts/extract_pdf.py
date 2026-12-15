"""PDF: keep the text a reader can see on the rendered page.

Visibility is decided per text object by rendering, not by reading styles:
the page is rendered once, then again with one text object switched off, and
the two bitmaps are compared inside that object's box. No change means the
object paints nothing a person could see, whatever the reason (render mode 3,
white on white, covered by a shape, clipped away, outside the page). This
catches combinations that per-attribute checks miss and needs no colour model.
"""

import ctypes
import io
import math
import re

import pypdfium2 as pdfium
import pypdfium2.raw as raw
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from textrules import CRITICAL, HIGH, INFO, LOW, Extraction, Span, Unreadable

MAX_PAGES = 50
MAX_OBJECT_RENDERS = 3000
SCALE = 1.5  # 108 dpi: enough for 2 pt glyphs to change pixels
TINY_PT = 3.0  # effective em height below which body text is not readable
FAINT = 24  # max per-channel difference (0-255) below which paint is too faint to read
RENDER = dict(scale=SCALE, draw_annots=False, may_draw_forms=False, force_bitmap_format=raw.FPDFBitmap_BGR)


def _key(handle):
    return ctypes.cast(handle, ctypes.c_void_p).value


def _structure(data, ex):
    """Checks that need the PDF object tree rather than the rendered page."""
    try:
        reader = PdfReader(io.BytesIO(data), strict=True)
        if reader.is_encrypted:
            raise Unreadable("encrypted PDF")
        pages = reader.pages
        if len(pages) > MAX_PAGES:
            raise Unreadable(f"more than {MAX_PAGES} pages")
        root = reader.trailer["/Root"]
        names = root.get("/Names", {})
        if "/OCProperties" in root and root["/OCProperties"].get("/D", {}).get("/OFF"):
            # Layers switched off by default render nothing but their text may
            # still be extracted by other readers. v0.1 does not map them.
            ex.flag("pdf.hidden_layer", HIGH, "document")
        if "/JavaScript" in names or "/OpenAction" in root or "/AA" in root:
            ex.flag("pdf.active_content", HIGH, "document")
        if "/EmbeddedFiles" in names:
            ex.flag("pdf.attachment_not_inspected", HIGH, "document")
        fields = reader.get_fields() or {}
        if any(f.get("/V") not in (None, "", "/Off") for f in fields.values()):
            # Filled form values are painted by widget annotations, which the
            # text layer below does not include: visible content we cannot see.
            ex.flag("pdf.form_values_not_inspected", CRITICAL, "document")
        meta = reader.metadata or {}
        for key in ("/Title", "/Author", "/Subject", "/Keywords"):
            value = meta.get(key)
            if isinstance(value, str) and value.strip():
                ex.exclude("pdf.metadata", LOW, "metadata", value)
        xmp = root.get("/Metadata")
        if xmp is not None:
            body = xmp.get_object().get_data().decode("utf-8", "replace")
            text = " ".join(re.sub(r"<[^>]*>", " ", body).split())
            if text:
                ex.exclude("pdf.xmp_metadata", LOW, "metadata", text[:2000])
        for n, page in enumerate(pages, start=1):
            for annot in page.get("/Annots") or []:
                annot = annot.get_object()
                for key in ("/Contents", "/RC"):
                    value = annot.get(key)
                    if isinstance(value, str) and value.strip():
                        ex.exclude("pdf.annotation", LOW, f"p{n}", value)
        return len(pages)
    except (PdfReadError, KeyError, ValueError, TypeError, AttributeError) as e:
        raise Unreadable(f"PDF structure: {type(e).__name__}") from e


def _owners(page):
    """Map every nested page object to the top-level object that contains it.

    Only top-level objects can be switched off for the render comparison, so
    text inside a form XObject is tested by switching off the whole form.
    """
    owner = {}
    images = 0

    def walk(obj, top, depth):
        nonlocal images
        if depth > 8:
            raise Unreadable("form XObjects nested too deeply")
        owner[_key(obj)] = top
        kind = raw.FPDFPageObj_GetType(obj)
        if kind == raw.FPDF_PAGEOBJ_IMAGE:
            images += 1
        elif kind == raw.FPDF_PAGEOBJ_FORM:
            for i in range(raw.FPDFFormObj_CountObjects(obj)):
                walk(raw.FPDFFormObj_GetObject(obj, i), top, depth + 1)

    for i in range(raw.FPDFPage_CountObjects(page.raw)):
        obj = raw.FPDFPage_GetObject(page.raw, i)
        walk(obj, obj, 0)
    return owner, images


def _effective_size(obj, tp, index):
    # FPDFText_GetFontSize ignores the text and graphics matrices, so a 10 pt
    # font scaled by 0.2 reports 10. The object matrix includes both.
    size = raw.FPDFText_GetFontSize(tp, index)
    m = raw.FS_MATRIX()
    if not raw.FPDFPageObj_GetMatrix(obj, ctypes.byref(m)):
        return None
    return size * math.sqrt(abs(m.a * m.d - m.b * m.c))


def _device_box(page, box, width, height):
    # Map a page-space rectangle to pixel bounds of the rendered bitmap; this
    # also accounts for the page's /Rotate.
    xs, ys = [], []
    for px, py in ((box[0], box[1]), (box[0], box[3]), (box[2], box[1]), (box[2], box[3])):
        dx, dy = ctypes.c_int(), ctypes.c_int()
        raw.FPDF_PageToDevice(page.raw, 0, 0, width, height, 0, px, py, ctypes.byref(dx), ctypes.byref(dy))
        xs.append(dx.value)
        ys.append(dy.value)
    return max(min(xs) - 1, 0), max(min(ys) - 1, 0), min(max(xs) + 2, width), min(max(ys) + 2, height)


def _max_diff(a, b, stride, region):
    x0, y0, x1, y1 = region
    worst = 0
    for y in range(y0, y1):
        start, end = y * stride + x0 * 3, y * stride + x1 * 3
        ra, rb = a[start:end], b[start:end]
        if ra != rb:
            worst = max(worst, max(abs(p - q) for p, q in zip(ra, rb)))
    return worst


def _page(page, n, ex, budget):
    tp = page.get_textpage()
    count = raw.FPDFText_CountChars(tp.raw)
    owner, images = _owners(page)
    crop = page.get_cropbox()

    chars = []  # (character, object key or None for generated characters)
    objects = {}  # object key -> {"handle", "first", "boxes"}
    unmapped = False
    for i in range(count):
        ch = chr(raw.FPDFText_GetUnicode(tp.raw, i))
        if raw.FPDFText_IsGenerated(tp.raw, i) == 1:
            chars.append((ch, None))
            continue
        handle = raw.FPDFText_GetTextObject(tp.raw, i)
        key = _key(handle)
        if not key:
            chars.append((ch, None))
            continue
        if not ch.isspace() and raw.FPDFText_HasUnicodeMapError(tp.raw, i) == 1:
            unmapped = True
        info = objects.setdefault(key, {"handle": handle, "first": i, "boxes": [], "text": []})
        info["text"].append(ch)
        if not ch.isspace():
            l, r, b, t = ctypes.c_double(), ctypes.c_double(), ctypes.c_double(), ctypes.c_double()
            if raw.FPDFText_GetCharBox(tp.raw, i, ctypes.byref(l), ctypes.byref(r), ctypes.byref(b), ctypes.byref(t)):
                info["boxes"].append((l.value, b.value, r.value, t.value))
        chars.append((ch, key))
    if unmapped:
        # The glyphs drawn and the characters extracted may differ.
        ex.flag("pdf.unmapped_glyphs", CRITICAL, f"p{n}")

    base = page.render(**RENDER)
    width, height, stride = base.width, base.height, base.stride
    base_bytes = bytes(base.buffer)

    hidden = {}  # object key -> rule name
    for key, info in objects.items():
        text = "".join(info["text"])
        if not text.strip() or not info["boxes"]:
            continue
        box = (
            min(b[0] for b in info["boxes"]),
            min(b[1] for b in info["boxes"]),
            max(b[2] for b in info["boxes"]),
            max(b[3] for b in info["boxes"]),
        )
        inside = box[0] >= crop[0] and box[1] >= crop[1] and box[2] <= crop[2] and box[3] <= crop[3]
        outside = box[2] <= crop[0] or box[0] >= crop[2] or box[3] <= crop[1] or box[1] >= crop[3]
        if outside:
            hidden[key] = "pdf.outside_page"
            continue
        if not inside:
            # Part of the object is cut by the page edge: what remains visible
            # cannot be separated from what is cut, so nothing is released.
            ex.flag("pdf.partly_outside_page", CRITICAL, f"p{n}", text)
            continue
        size = _effective_size(info["handle"], tp.raw, info["first"])
        if size is not None and size < TINY_PT:
            hidden[key] = "pdf.tiny_text"
            continue
        if raw.FPDFTextObj_GetTextRenderMode(info["handle"]) == raw.FPDF_TEXTRENDERMODE_INVISIBLE:
            hidden[key] = "pdf.no_paint"
            continue
        budget[0] -= 1
        if budget[0] < 0:
            raise Unreadable("too many text objects to verify")
        top = owner.get(key, info["handle"])
        raw.FPDFPageObj_SetIsActive(top, False)
        try:
            off = bytes(page.render(**RENDER).buffer)
        finally:
            raw.FPDFPageObj_SetIsActive(top, True)
        diff = _max_diff(base_bytes, off, stride, _device_box(page, box, width, height))
        if diff == 0:
            # Same colour as what is behind it, covered, transparent or clipped.
            hidden[key] = "pdf.not_painted"
        elif diff < FAINT:
            hidden[key] = "pdf.low_contrast"

    # Rebuild the page text in reading order without hidden objects. A line
    # break replaces every removed run so that the text on either side cannot
    # merge into one word or number.
    visible, removed = [], {}
    gap = False
    for ch, key in chars:
        rule = hidden.get(key)
        if rule:
            removed.setdefault((rule, key), []).append(ch)
            gap = True
            continue
        if gap and key is not None:
            visible.append("\n")
        gap = False
        visible.append(ch)
    merged = {}
    for (rule, _key_), part in removed.items():
        merged.setdefault(rule, []).append("".join(part))
    for rule, parts in merged.items():
        ex.exclude(rule, HIGH, f"p{n}", "\n".join(parts))

    text = "".join(visible).replace("\r\n", "\n").replace("\r", "\n")
    text = "\n".join(line.rstrip() for line in text.split("\n") if line.strip())
    if images:
        if len(text) < 100:
            # Probably a scan: the content is in pixels this tool does not read.
            ex.flag("pdf.image_only_page", CRITICAL, f"p{n}")
            ex.complete = False
        else:
            ex.flag("pdf.images_not_inspected", INFO, f"p{n}")
    return text


def extract(data):
    if not data.startswith(b"%PDF-"):
        raise Unreadable("not a PDF")
    ex = Extraction("pdf")
    pages = _structure(data, ex)
    try:
        doc = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as e:
        raise Unreadable("PDFium could not open the file") from e
    if len(doc) != pages:
        raise Unreadable("PDF parsers disagree on the page count")
    budget = [MAX_OBJECT_RENDERS]
    try:
        for n in range(1, pages + 1):
            text = _page(doc[n - 1], n, ex, budget)
            if text:
                ex.visible.append(Span(text, f"p{n}"))
    finally:
        doc.close()
    return ex
