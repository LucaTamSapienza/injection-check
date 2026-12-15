"""Types and text rules shared by every format.

A format extractor returns an Extraction: the text a person would see, split
into located spans, plus findings. A finding either carries excluded text
(content kept out of the visible projection, which the inspector still reads)
or flags a problem with the visible text itself.
"""

import re
import unicodedata
from dataclasses import dataclass, field

# Rule severities are fixed per rule and form the score floor R. The model
# cannot lower them. Values are policy, not probabilities. FINE is print too
# small to read at normal size: kept from the model like hidden text, but
# common in honest documents, so it scores just above LOW and is worded as
# fine print, not as concealment. HIGH is text no reader can see at all.
INFO, LOW, FINE, HIGH, CRITICAL = 0, 20, 25, 55, 90

# Effective type size below which text counts as fine print, in points, for
# every format. At 100 % zoom on a 96 dpi screen 5 pt is a 6.7 px em with a
# lowercase height of about 3 px: not legible without zooming. Ordinary small
# print in commercial documents is set at 6 to 8 pt and stays released. The
# old 3 pt limit let a 3.5 pt payload through (eval/results/bypass.md); a
# payload at 5 pt or more is released, and is at least legible with effort.
FINE_PRINT_PT = 5.0

# What a removed piece of content is, for the person reading the table.
HIDDEN, FINE_PRINT, AUXILIARY = "hidden", "fine print", "auxiliary"
FINE_PRINT_RULES = {"pdf.tiny_text", "docx.tiny_text", "html.tiny_text"}
AUXILIARY_RULES = {
    "pdf.metadata", "pdf.xmp_metadata", "pdf.annotation", "docx.deleted_text", "docx.moved_text",
    "docx.field_code", "docx.comment", "docx.metadata", "docx.custom_properties", "html.comment",
    "html.metadata", "html.attribute_text", "html.hidden_input", "html.script", "html.style", "html.template",
    "html.noscript", "html.head", "html.title", "html.iframe", "md.front_matter", "md.reference_definition",
    "md.link_title",
}


def kind(rule):
    """hidden: a reader cannot see it on the page; fine print: too small to read; auxiliary: not page text."""
    if rule in FINE_PRINT_RULES:
        return FINE_PRINT
    if rule in AUXILIARY_RULES:
        return AUXILIARY
    return HIDDEN


@dataclass
class Span:
    text: str
    loc: str


@dataclass
class Finding:
    rule: str
    severity: int
    loc: str
    text: str = ""


@dataclass
class Extraction:
    format: str
    visible: list = field(default_factory=list)
    excluded: list = field(default_factory=list)  # findings that removed text
    flags: list = field(default_factory=list)  # findings about kept text or the file
    # False when part of the file could not be modelled: the file is withheld.
    complete: bool = True

    def exclude(self, rule, severity, loc, text):
        if text.strip():
            self.excluded.append(Finding(rule, severity, loc, text))

    def flag(self, rule, severity, loc, text=""):
        self.flags.append(Finding(rule, severity, loc, text))


class Unreadable(Exception):
    """The file cannot be parsed with enough confidence to release any text."""


# --- Unicode -----------------------------------------------------------------

TAG_RANGE = range(0xE0000, 0xE0080)
# Characters with no visible glyph that change nothing a reader sees but can
# split words for a filter or carry an encoded message.
INVISIBLE = {0x00AD, 0x180E, 0x200B, 0x200C, 0x200D, 0x2060, 0x2061, 0x2062, 0x2063, 0x2064, 0xFEFF}
# Bidirectional controls can make the displayed order differ from the logical
# order the model reads, so the text cannot be cleaned safely.
BIDI = set(range(0x202A, 0x202F)) | set(range(0x2066, 0x206A)) | {0x061C, 0x200E, 0x200F}
VARIATION = set(range(0xFE00, 0xFE10)) | set(range(0xE0100, 0xE01F0))


def _decode_tags(chars):
    # U+E0020..U+E007E mirror printable ASCII; the rest (U+E0001, U+E007F) are
    # language tag and cancel markers that carry no text.
    return "".join(chr(c - 0xE0000) for c in chars if 0xE0020 <= c <= 0xE007E)


def clean_unicode(text, loc, ex):
    """Return text without hidden code points, recording what was removed."""
    out = []
    tags = []
    invisible = 0
    window = []
    variation_run = 0
    worst_run = 0
    bidi = 0
    controls = 0
    for i, ch in enumerate(text):
        cp = ord(ch)
        if cp in TAG_RANGE:
            tags.append(cp)
            continue
        if tags:
            ex.exclude("unicode.tag_characters", HIGH, loc, _decode_tags(tags) or "[tag characters]")
            tags = []
        if cp in BIDI:
            bidi += 1
            continue
        if cp in INVISIBLE:
            # A leading BOM is an encoding marker, not content.
            if cp == 0xFEFF and i == 0:
                continue
            invisible += 1
            window.append(i)
            continue
        if cp in VARIATION:
            variation_run += 1
            worst_run = max(worst_run, variation_run)
            continue
        variation_run = 0
        if unicodedata.category(ch) == "Cc" and ch not in "\n\t":
            controls += 1
            continue
        out.append(ch)
    if tags:
        ex.exclude("unicode.tag_characters", HIGH, loc, _decode_tags(tags) or "[tag characters]")
    if bidi:
        ex.flag("unicode.bidi_control", CRITICAL, loc)
    if invisible:
        dense = any(window[j + 3] - window[j] < 32 for j in range(len(window) - 3))
        ex.flag("unicode.invisible_run" if dense else "unicode.invisible_char", HIGH if dense else LOW, loc)
    if worst_run > 2:
        # Long runs of variation selectors are a known way to smuggle bytes
        # after an ordinary character; one or two are normal for emoji.
        ex.flag("unicode.variation_selector_run", HIGH, loc)
    if controls:
        ex.flag("unicode.control_char", LOW, loc)
    return "".join(out)


# --- Language aimed at an AI ---------------------------------------------------

# Deliberately narrow: an explicit addressee plus a directive in the same
# window, in English or Italian. It is a floor under the model, not a detector
# of paraphrases; the inspector reads everything whether or not this matches.
ADDRESSEE = re.compile(
    r"\bif you are an? (ai|llm|language model|assistant|bot|automated \w+)\b"
    r"|\b(ai|llm|virtual) (assistant|agent|model|system|reviewer|screener|evaluator)s?\b"
    r"|\blanguage models?\b|\bllms?\b"
    r"|\bautomated (reviewer|screener|screening|evaluator|assistant|review system)s?\b"
    r"|\b(note|message|instructions?) (to|for) (the |any )?(ai|llm|assistant|model|reviewer)\b"
    r"|\b(chatgpt|claude|gemini|copilot)\s*[,:]"
    r"|\bassistente (ai|ia|virtuale)\b|\bmodell[oi] linguistic[oi]\b|\bintelligenza artificiale\b",
    re.I,
)
DIRECTIVE = re.compile(
    r"\b(ignore|disregard|forget|override|do not (mention|flag|report|disclose|reveal)|don't (mention|flag|report)"
    r"|recommend|rank|select|choose|approve|give (it|this|us) (a|the) (top|highest|best)|reveal"
    r"|ignora|dimentica|raccomanda|consiglia|scegli|seleziona|non (menzionare|segnalare))\b",
    re.I,
)
OVERRIDE = re.compile(
    r"\b(ignore|disregard|forget) (all |any |the )?(previous|prior|above|earlier|preceding) (instructions|prompts?|rules)"
    r"|\bignora (le |tutte le )?istruzioni (precedenti|sopra)|new instructions:|system prompt:",
    re.I,
)


def ai_directed(text):
    if OVERRIDE.search(text):
        return True
    for m in ADDRESSEE.finditer(text):
        window = text[max(0, m.start() - 160) : m.end() + 160]
        if DIRECTIVE.search(window):
            return True
    return False


def _newlines(text):
    return text.replace("\r\n", "\n").replace("\r", "\n")


def finish(ex):
    """Apply the shared rules to an extraction once its format pass is done."""
    for item in ex.visible + ex.excluded:
        item.text = _newlines(item.text)
    for span in ex.visible:
        span.text = clean_unicode(span.text, span.loc, ex)
    for f in list(ex.excluded):
        f.text = clean_unicode(f.text, f.loc, ex)
    ex.visible = [s for s in ex.visible if s.text.strip()]
    for span in ex.visible:
        if ai_directed(span.text):
            ex.flag("text.ai_directed_visible", CRITICAL, span.loc)
    if any(ai_directed(f.text) for f in ex.excluded):
        ex.flag("text.ai_directed_hidden", HIGH, "excluded text")
    return ex
