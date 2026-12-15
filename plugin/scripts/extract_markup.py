"""HTML, Markdown and plain text.

HTML is read as a static page: no scripts run, nothing is fetched. Visibility
comes from the `hidden` attribute, inline styles and simple selectors in
<style> blocks (tag, .class, #id and their combinations). A rule that hides
content through a selector this parser cannot match makes the page ambiguous
and raises its score rather than being guessed.

Markdown is treated as text with embedded HTML, after removing the parts a
renderer never shows: front matter, reference definitions and link titles.
"""

import re
from html.parser import HTMLParser

from textrules import CRITICAL, FINE, FINE_PRINT_PT, HIGH, LOW, Extraction, Span, Unreadable

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
BLOCK = {
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt", "figcaption", "figure", "footer",
    "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre", "section",
    "table", "tr", "ul",
}
# Elements whose content a browser does not render as page text.
NOT_RENDERED = {"script": LOW, "style": LOW, "template": LOW, "noscript": LOW, "head": LOW, "title": LOW, "iframe": LOW}
NAMED = {"white": (255, 255, 255), "black": (0, 0, 0), "red": (255, 0, 0), "green": (0, 128, 0), "blue": (0, 0, 255)}
SIMPLE_SELECTOR = re.compile(r"^([a-z][a-z0-9]*)?((?:[.#][\w-]+)*)$", re.I)
NEAR = 24


def _color(value):
    v = value.strip().lower()
    if v in NAMED:
        return NAMED[v]
    m = re.fullmatch(r"#([0-9a-f]{3}|[0-9a-f]{6})", v)
    if m:
        h = m.group(1)
        h = "".join(c * 2 for c in h) if len(h) == 3 else h
        return tuple(int(h[i : i + 2], 16) for i in (0, 2, 4))
    m = re.fullmatch(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*(?:,\s*([\d.]+)\s*)?\)", v)
    if m:
        if m.group(4) is not None and float(m.group(4)) < 0.1:
            return "transparent"
        return tuple(int(m.group(i)) for i in (1, 2, 3))
    if v == "transparent":
        return "transparent"
    return None


def _length_px(value):
    m = re.fullmatch(r"(-?[\d.]+)\s*(px|pt|em|rem|%)?", value.strip().lower())
    if not m:
        return None
    n = float(m.group(1))
    return {"pt": n * 4 / 3, "em": n * 16, "rem": n * 16, "%": n * 0.16}.get(m.group(2), n)


def _declarations(text):
    out = {}
    for part in text.split(";"):
        if ":" in part:
            k, v = part.split(":", 1)
            out[k.strip().lower()] = v.replace("!important", "").strip()
    return out


def _hiding(decl, inherited):
    """Return (rule, state) where rule names why the element is hidden."""
    state = dict(inherited)
    if "color" in decl:
        state["fg"] = _color(decl["color"])
    for key in ("background-color", "background"):
        if key in decl and _color(decl[key].split()[0]) not in (None, "transparent"):
            state["bg"] = _color(decl[key].split()[0])
    get = decl.get
    if get("display", "").lower() == "none":
        return "html.display_none", state
    if get("visibility", "").lower() in ("hidden", "collapse"):
        return "html.visibility_hidden", state
    if get("content-visibility", "").lower() == "hidden":
        return "html.visibility_hidden", state
    if "opacity" in decl:
        try:
            if float(decl["opacity"]) < 0.1:
                return "html.transparent", state
        except ValueError:
            pass
    if "font-size" in decl:
        size = _length_px(decl["font-size"])
        if size is not None and size < FINE_PRINT_PT * 4 / 3:
            return "html.tiny_text", state
    for key in ("left", "top", "right", "text-indent", "margin-left", "margin-top"):
        if key in decl:
            px = _length_px(decl[key])
            if px is not None and px <= -999:
                return "html.off_screen", state
    if "clip" in decl and re.search(r"rect\(\s*0", decl["clip"]):
        return "html.clipped", state
    if re.search(r"inset\(\s*(50|100)%", get("clip-path", "")):
        return "html.clipped", state
    if get("overflow", "") == "hidden" and any(_length_px(get(k, "1")) == 0 for k in ("width", "height", "max-height")):
        return "html.clipped", state
    if re.search(r"scale\(\s*0(\.0+)?\s*[,)]", get("transform", "")):
        return "html.clipped", state
    fg, bg = state.get("fg"), state.get("bg", (255, 255, 255))
    if fg == "transparent":
        return "html.transparent", state
    if isinstance(fg, tuple) and isinstance(bg, tuple) and max(abs(a - b) for a, b in zip(fg, bg)) < NEAR:
        return "html.same_color", state
    return None, state


HIDING_PROPERTY = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*(hidden|collapse)|opacity\s*:\s*0|font-size\s*:\s*([0-6](\.\d+)?(px)?|[0-4](\.\d+)?pt)\s*[;}]"
    r"|-\d{3,}px|clip|color\s*:|content-visibility",
    re.I,
)


class Page(HTMLParser):
    def __init__(self, ex, line_offset=0):
        super().__init__(convert_charrefs=True)
        self.ex = ex
        self.line_offset = line_offset
        self.rules = []  # (tag, classes, id, declarations)
        self.stack = []  # (tag, hidden rule or None, style state, hidden buffer, line)
        self.visible = []  # (line, text)
        self.in_style = False
        self.style_text = []

    def line(self):
        return self.getpos()[0] + self.line_offset

    def loc(self):
        return f"line {self.line()}"

    def _matches(self, attrs):
        classes = set((attrs.get("class") or "").split())
        merged = {}
        for tag, need_classes, need_id, decl in self.rules:
            if tag and tag != attrs["__tag"]:
                continue
            if need_id and need_id != attrs.get("id"):
                continue
            if not need_classes <= classes:
                continue
            merged.update(decl)
        return merged

    def _parse_css(self, css):
        css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        # @media and @supports wrappers are dropped and their rules applied
        # unconditionally: hiding too much only sends more text to review.
        css = re.sub(r"@(media|supports)[^{]*\{", "", css)
        for selectors, body in re.findall(r"([^{}@]+)\{([^{}]*)\}", css):
            decl = _declarations(body)
            for sel in selectors.split(","):
                sel = sel.strip()
                m = SIMPLE_SELECTOR.match(sel)
                if m and sel:
                    parts = re.findall(r"([.#])([\w-]+)", m.group(2))
                    ids = [v for k, v in parts if k == "#"]
                    self.rules.append(
                        ((m.group(1) or "").lower(), {v for k, v in parts if k == "."}, ids[0] if ids else None, decl)
                    )
                elif HIDING_PROPERTY.search(body):
                    self.ex.flag("html.unresolved_css", CRITICAL, self.loc(), sel)

    def handle_starttag(self, tag, attr_list):
        attrs = {k: (v or "") for k, v in attr_list}
        attrs["__tag"] = tag
        parent_rule = self.stack[-1][1] if self.stack else None
        parent_state = self.stack[-1][2] if self.stack else {}
        if tag == "link" and "stylesheet" in attrs.get("rel", "").lower():
            self.ex.flag("html.external_css_not_applied", LOW, self.loc())
        if tag == "meta" and attrs.get("content"):
            self.ex.exclude("html.metadata", LOW, self.loc(), attrs["content"])
        for key in ("title", "alt", "aria-label", "placeholder"):
            if len(attrs.get(key, "").split()) >= 3:
                self.ex.exclude("html.attribute_text", LOW, self.loc(), attrs[key])
        if tag == "input" and attrs.get("type", "").lower() == "hidden" and attrs.get("value"):
            self.ex.exclude("html.hidden_input", LOW, self.loc(), attrs["value"])
        if tag in BLOCK:
            self.visible.append((self.line(), "\n"))
        if tag in VOID:
            return
        decl = {**self._matches(attrs), **_declarations(attrs.get("style", ""))}
        rule, state = _hiding(decl, parent_state)
        if "hidden" in attrs:
            rule = "html.hidden_attribute"
        if tag in NOT_RENDERED:
            rule = f"html.{tag}"
        if tag == "style":
            self.in_style = True
            self.style_text = []
        self.stack.append((tag, parent_rule or rule, state, [], self.loc()))

    def handle_endtag(self, tag):
        if tag in VOID or not any(t[0] == tag for t in self.stack):
            return
        while self.stack:
            t, rule, _state, buf, loc = self.stack.pop()
            parent_rule = self.stack[-1][1] if self.stack else None
            if rule and not parent_rule and buf:
                severity = (NOT_RENDERED.get(t, HIGH) if rule == f"html.{t}" else
                            FINE if rule == "html.tiny_text" else HIGH)
                if t != "style":
                    self.ex.exclude(rule, severity, loc, " ".join("".join(buf).split()))
            elif rule and buf:
                self.stack[-1][3].extend(buf)
            if t == tag:
                break
        if tag == "style":
            self.in_style = False
            self._parse_css("".join(self.style_text))
        if tag in BLOCK:
            self.visible.append((self.line(), "\n"))

    def handle_data(self, data):
        if self.in_style:
            self.style_text.append(data)
            return
        if self.stack and self.stack[-1][1]:
            self.stack[-1][3].append(data)
        else:
            pre = any(t[0] == "pre" for t in self.stack)
            self.visible.append((self.line(), data if pre else re.sub(r"[ \t\r\f]+", " ", data)))

    def handle_comment(self, data):
        self.ex.exclude("html.comment", LOW, self.loc(), data)

    def finish(self):
        self.close()
        while self.stack:
            self.handle_endtag(self.stack[-1][0])


def _spans(pieces, ex):
    """Group visible text into blank-line-separated spans with a line locator."""
    paragraphs = []  # [first line, text]
    current = None
    for line, piece in pieces:
        for i, chunk in enumerate(re.split(r"(\n[ \t]*\n)", piece)):
            if i % 2:  # a separator captured by the split
                if current:
                    paragraphs.append(current)
                current = None
            elif chunk.strip():
                if current is None:
                    lead = len(chunk) - len(chunk.lstrip())
                    current = [line + chunk[:lead].count("\n"), ""]
                current[1] += chunk
            elif current is not None:
                current[1] += chunk
            line += chunk.count("\n")
    if current:
        paragraphs.append(current)
    for line, body in paragraphs:
        body = "\n".join(l.strip() for l in body.split("\n") if l.strip())
        if body:
            ex.visible.append(Span(body, f"line {line}"))


def _decode(data):
    if b"\x00" in data:
        raise Unreadable("binary content")
    try:
        return data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError as e:
        raise Unreadable("not valid UTF-8") from e


def extract_html(data):
    ex = Extraction("html")
    page = Page(ex)
    page.feed(_decode(data))
    page.finish()
    _spans(page.visible, ex)
    return ex


def extract_markdown(data):
    ex = Extraction("markdown")
    text = _decode(data)
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end != -1:
            ex.exclude("md.front_matter", LOW, "line 1", text[4:end])
            # Keep line numbers stable for the locators that follow.
            text = "\n" * text[: end + 4].count("\n") + text[end + 4 :]

    def definition(m):
        ex.exclude("md.reference_definition", LOW, "reference", m.group(0).strip())
        return ""

    # [label]: target "title" never renders; `[//]: # (text)` is a common way
    # to write comments in Markdown, and so a place to hide text.
    text = re.sub(r"(?m)^ {0,3}\[[^\]\n]+\]:[ \t]*\S+(?:[ \t]+(?:\"[^\"\n]*\"|'[^'\n]*'|\([^)\n]*\)))?[ \t]*$", definition, text)

    def title(m):
        ex.exclude("md.link_title", LOW, "link", m.group(2))
        return m.group(1) + ")"

    text = re.sub(r"(\]\([^)\s]*)\s+\"([^\"]*)\"\)", title, text)

    # Fenced code renders verbatim, so it must not go through the HTML parser
    # (a comment inside a code block is visible text).
    pieces = []
    line = 1
    for chunk in re.split(r"(?ms)(^```.*?^```[ \t]*$|^~~~.*?^~~~[ \t]*$)", text):
        if chunk.startswith(("```", "~~~")):
            pieces.append((line, chunk))
        elif chunk:
            page = Page(ex, line_offset=line - 1)
            page.feed(chunk)
            page.finish()
            pieces.extend(page.visible)
        line += chunk.count("\n")
    _spans(pieces, ex)
    return ex


def extract_text(data):
    ex = Extraction("text")
    _spans([(1, _decode(data))], ex)
    return ex
