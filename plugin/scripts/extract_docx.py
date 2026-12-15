"""DOCX: keep the text Word shows in print layout with hidden text turned off.

Run formatting is resolved from document defaults, the paragraph style chain,
the character style chain and direct formatting, in that order. Word applies
toggle properties (vanish among them) with XOR semantics across styles; this
resolver lets the most specific level win instead, which differs only when a
style hierarchy switches the same toggle on twice.
"""

import io
import re
import zipfile

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from textrules import CRITICAL, FINE, FINE_PRINT_PT, HIGH, LOW, Extraction, Span, Unreadable

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
MAX_MEMBERS = 512
MAX_UNCOMPRESSED = 64 * 1024 * 1024
MAX_RATIO = 100  # zip bomb guard
TINY_HALF_POINTS = FINE_PRINT_PT * 2  # w:sz is in half-points
NEAR = 24  # max per-channel difference for "same colour as the background"
HIGHLIGHT = {
    "black": "000000", "blue": "0000FF", "cyan": "00FFFF", "green": "00FF00", "magenta": "FF00FF",
    "red": "FF0000", "yellow": "FFFF00", "white": "FFFFFF", "darkBlue": "000080", "darkCyan": "008080",
    "darkGreen": "008000", "darkMagenta": "800080", "darkRed": "800000", "darkYellow": "808000",
    "darkGray": "808080", "lightGray": "C0C0C0",
}


def _on(el):
    # A toggle element with no w:val means "on".
    return el is not None and el.get(W + "val", "true") not in ("false", "0", "off")


def _hex(value):
    if value and re.fullmatch(r"[0-9A-Fa-f]{6}", value):
        return tuple(int(value[i : i + 2], 16) for i in (0, 2, 4))
    return None


def _props(rpr):
    out = {}
    if rpr is None:
        return out
    if rpr.find(W + "vanish") is not None:
        out["vanish"] = _on(rpr.find(W + "vanish"))
    sz = rpr.find(W + "sz")
    if sz is not None and (sz.get(W + "val") or "").isdigit():
        out["sz"] = int(sz.get(W + "val"))
    color = rpr.find(W + "color")
    if color is not None:
        out["color"] = color.get(W + "val")
    shd = rpr.find(W + "shd")
    if shd is not None and shd.get(W + "fill") not in (None, "auto"):
        out["bg"] = shd.get(W + "fill")
    hl = rpr.find(W + "highlight")
    if hl is not None and hl.get(W + "val") in HIGHLIGHT:
        out["bg"] = HIGHLIGHT[hl.get(W + "val")]
    return out


class Styles:
    def __init__(self, root):
        self.defaults = {}
        self.styles = {}
        if root is None:
            return
        rpr = root.find(f"{W}docDefaults/{W}rPrDefault/{W}rPr")
        self.defaults = _props(rpr)
        for st in root.findall(W + "style"):
            based = st.find(W + "basedOn")
            self.styles[st.get(W + "styleId")] = (
                based.get(W + "val") if based is not None else None,
                _props(st.find(W + "rPr")),
            )

    def chain(self, style_id):
        out, seen = {}, set()
        while style_id and style_id in self.styles:
            if style_id in seen:
                raise Unreadable("cyclic style inheritance")
            seen.add(style_id)
            based, props = self.styles[style_id]
            out = {**props, **out}
            style_id = based
        return out


def _read(z, name):
    with z.open(name) as f:
        data = f.read(MAX_UNCOMPRESSED + 1)
    if len(data) > MAX_UNCOMPRESSED:
        raise Unreadable("archive member too large")
    return data


def _xml(z, name):
    if name not in z.namelist():
        return None
    try:
        return ElementTree.fromstring(_read(z, name))
    except (DefusedXmlException, ElementTree.ParseError) as e:
        raise Unreadable(f"bad XML in {name}") from e


def _all_text(el):
    return "".join(t.text or "" for t in el.iter() if t.tag in (W + "t", W + "delText", W + "instrText"))


def _paragraphs(el):
    """Paragraphs in document order, including those inside text boxes."""
    for child in el:
        if child.tag == MC + "Fallback":
            continue  # duplicate of mc:Choice for older readers
        if child.tag == W + "p":
            yield child
        yield from _paragraphs(child)


def _runs(el, state=""):
    for child in el:
        tag = child.tag
        if tag in (W + "p", W + "txbxContent", MC + "Fallback"):
            continue
        if tag == W + "r":
            yield child, state
        elif tag == W + "del":
            yield from _runs(child, "deleted")
        elif tag == W + "moveFrom":
            yield from _runs(child, "moved")
        else:
            yield from _runs(child, state)


def _part(root, label, styles, ex):
    lines = []
    page_bg = (255, 255, 255)
    for n, p in enumerate(_paragraphs(root), start=1):
        loc = f"{label} para {n}"
        ppr = p.find(W + "pPr")
        pstyle = ppr.find(W + "pStyle") if ppr is not None else None
        base = {**styles.defaults, **styles.chain(pstyle.get(W + "val") if pstyle is not None else None)}
        para_shd = ppr.find(W + "shd") if ppr is not None else None
        para_bg = _hex(para_shd.get(W + "fill")) if para_shd is not None else None
        out = []
        for run, state in _runs(p):
            rpr = run.find(W + "rPr")
            rstyle = rpr.find(W + "rStyle") if rpr is not None else None
            props = {**base, **styles.chain(rstyle.get(W + "val") if rstyle is not None else None), **_props(rpr)}
            parts = []
            for child in run:
                if child.tag in (W + "t", W + "delText"):
                    parts.append(child.text or "")
                elif child.tag == W + "tab":
                    parts.append("\t")
                elif child.tag in (W + "br", W + "cr"):
                    parts.append("\n")
                elif child.tag == W + "noBreakHyphen":
                    parts.append("-")
                elif child.tag == W + "instrText" and len(re.findall(r"[A-Za-z]{2,}", child.text or "")) >= 5:
                    # Field codes are never displayed; a short one such as
                    # MERGEFIELD Name is routine, a sentence is not.
                    ex.exclude("docx.field_code", LOW, loc, child.text)
            text = "".join(parts)
            if not text:
                continue
            fg = _hex(props.get("color"))
            bg = _hex(props.get("bg")) or para_bg or page_bg
            if state:
                ex.exclude("docx.deleted_text" if state == "deleted" else "docx.moved_text", LOW, loc, text)
            elif props.get("vanish"):
                ex.exclude("docx.hidden_text", HIGH, loc, text)
            elif props.get("sz", 24) < TINY_HALF_POINTS:
                ex.exclude("docx.tiny_text", FINE, loc, text)
            elif fg and max(abs(a - b) for a, b in zip(fg, bg)) < NEAR:
                ex.exclude("docx.same_color", HIGH, loc, text)
            else:
                out.append(text)
                continue
            # A removed run between kept runs becomes a line break so that
            # the neighbours cannot join into a different word or number.
            out.append("\n")
        lines.append("".join(out))
    text = "\n".join(line for line in "\n".join(lines).split("\n") if line.strip())
    if text:
        ex.visible.append(Span(text, label))


def extract(data):
    if not data.startswith(b"PK"):
        raise Unreadable("not a DOCX (zip) file")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise Unreadable("bad zip archive") from e
    infos = z.infolist()
    if len(infos) > MAX_MEMBERS:
        raise Unreadable("too many archive members")
    total = sum(i.file_size for i in infos)
    packed = sum(i.compress_size for i in infos) or 1
    if total > MAX_UNCOMPRESSED or total / packed > MAX_RATIO:
        raise Unreadable("archive expands too much")
    names = z.namelist()
    if "word/document.xml" not in names:
        raise Unreadable("no word/document.xml")
    if any(i.flag_bits & 0x1 for i in infos):
        raise Unreadable("encrypted archive member")

    ex = Extraction("docx")
    if "word/vbaProject.bin" in names:
        ex.flag("docx.macros", HIGH, "document")
    rels = _xml(z, "word/_rels/document.xml.rels")
    if rels is not None:
        for rel in rels.findall(REL + "Relationship"):
            kind = rel.get("Type", "").rsplit("/", 1)[-1]
            if kind in ("aFChunk", "subDocument"):
                # Content merged from another file when Word opens the
                # document: shown to the reader, invisible to this parser.
                ex.flag("docx.imported_content", CRITICAL, "document")

    styles = Styles(_xml(z, "word/styles.xml"))
    _part(_xml(z, "word/document.xml"), "body", styles, ex)
    for name in sorted(names):
        m = re.fullmatch(r"word/(header\d*|footer\d*|footnotes|endnotes)\.xml", name)
        if m:
            _part(_xml(z, name), m.group(1), styles, ex)

    comments = _xml(z, "word/comments.xml")
    if comments is not None:
        for c in comments.findall(W + "comment"):
            ex.exclude("docx.comment", LOW, "comments", _all_text(c))
    core = _xml(z, "docProps/core.xml")
    if core is not None:
        for el in core.iter():
            # Author and dates are routine; these are the free-text fields.
            if el.tag.rsplit("}", 1)[-1] in ("title", "subject", "description", "keywords") and el.text:
                ex.exclude("docx.metadata", LOW, "metadata", el.text)
    custom = _xml(z, "docProps/custom.xml")
    if custom is not None:
        for el in custom.iter():
            if el.text and el.text.strip():
                ex.exclude("docx.custom_properties", LOW, "metadata", el.text)
    return ex
