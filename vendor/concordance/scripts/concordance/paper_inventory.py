"""Read a paper and list its quotations, in-text citations and reference entries.

Every listed text is cut from the paper itself. The reader fails closed: what
it cannot read becomes a problem, never a silent skip.
"""
from __future__ import annotations

import hashlib
import html
import importlib
import re
import unicodedata
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree

from . import paper_held

SUPPORTED = (".md", ".txt", ".html", ".htm", ".docx")


class InputError(Exception):
    """The paper itself could not be opened or read."""


@dataclass
class Para:
    line: int                      # line number, or paragraph number for docx
    kind: str = "body"             # body | heading | quote | footnote
    lines: list = field(default_factory=list)   # [(line, text as read, indented)]
    links: list = field(default_factory=list)   # [(link text, url)]
    fid: str | None = None         # footnote id
    level: int = 0                 # heading level
    listed: bool = False           # numbered by the word processor
    view: str = ""                 # HTML and Word: the file from the paragraph before through this one
    number: int = 0                # place in the list given to the readers
    also: list = field(default_factory=list)       # in the file but not in the plain reading
    pictures: list = field(default_factory=list)   # pictures nobody has read

    @property
    def text(self) -> str:
        return " ".join(" ".join(t for _, t, _ in self.lines).split())


def sha256_file(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# ---- readers ---------------------------------------------------------------

_REF_HEADING = re.compile(
    r"^(?:\d+\.?\s+)?(references?|reference list|bibliography|works cited|"
    r"literature cited|sources|sources cited|further reading|works consulted)\s*:?$", re.I)
_LIST_MARK = re.compile(r"^\s*(?:\[(\d+)\]|(\d+)[.)](?=\s)|[-*+•](?=\s))\s*")
_SUP = str.maketrans("0123456789", "\u2070\u00b9\u00b2\u00b3\u2074\u2075\u2076\u2077\u2078\u2079")
_SUP_BACK = str.maketrans("\u2070\u00b9\u00b2\u00b3\u2074\u2075\u2076\u2077\u2078\u2079", "0123456789")


# Only these are tags. "<Keller, 2014>" is something the writer wrote.
_TAG_NAMES = set("""a abbr acronym address area article aside audio b base bdi bdo big blockquote body br button
canvas caption center cite code col colgroup data datalist dd del details dfn dialog div dl dt em embed fieldset
figcaption figure font footer form h1 h2 h3 h4 h5 h6 head header hgroup hr html i iframe img input ins kbd label
legend li link main map mark math menu meta meter nav nobr noscript object ol optgroup option output p param
picture pre progress q rp rt ruby s samp script search section select slot small source span strike strong style
sub summary sup svg table tbody td template textarea tfoot th thead time title tr track tt u ul var video wbr
circle defs ellipse foreignobject g line lineargradient path polygon polyline radialgradient rect stop symbol text
tspan use desc mi mn mo mrow msup msub mfrac msqrt mtext mstyle semantics annotation""".split())
_TAG = re.compile(r"(?i)</?(?:(?:%s)(?=[\s/>])|[a-z][a-z0-9]*-[a-z0-9-]+)[^<>]*>" % "|".join(sorted(_TAG_NAMES, key=len, reverse=True)))
# Attributes that shape the page and carry no words of the paper.
_MARKUP_ATTRS = set("""class id style rel type charset lang xml:lang dir width height role colspan rowspan align
valign border target xmlns http-equiv media crossorigin referrerpolicy loading decoding tabindex scope start
reversed viewbox fill stroke d points x y x1 x2 y1 y2 cx cy r rx ry transform stroke-width version
xmlns:xlink""".split())
# Elements a browser sets apart from the words beside them.
_APART = {"button", "select", "option", "textarea", "svg", "text", "object", "table", "tr", "td", "th", "br", "p",
          "div", "li"}
_OPEN, _SHUT = 0xF0000, 0x100000          # private characters that mark where a link stands


def _mark_link(links: list, label: str, url: str) -> str:
    links.append((label, url))
    n = len(links) - 1
    return chr(_OPEN + n) + label + chr(_SHUT + n)


def _place(para: "Para") -> None:
    """Take the link marks out and note where in the paragraph each link stands."""
    joined = " ".join(t for _, t, _ in para.lines)
    strip = lambda t: re.sub("[\U000F0000-\U0010FFFD]", "", t)

    def at(k):
        before = strip(joined[:k])
        flat = " ".join(before.split())
        return len(flat) + (1 if flat and before[-1:].isspace() else 0)

    links = []
    for n, (label, url) in enumerate(para.links):
        a, b = joined.find(chr(_OPEN + n)), joined.find(chr(_SHUT + n))
        if a >= 0 and b >= a:
            start = at(a)
            label = " ".join(strip(joined[a:b]).split())
            links.append((label, url, start))
        else:
            links.append((" ".join(strip(label).split()), url, -1))
    para.links = links
    para.lines = [(n, strip(t), ind) for n, t, ind in para.lines]


_SUP_LIST = r"\s*\d+[a-z]?(?:\s*[,\-\u2013]\s*\d+)*\s*"


def _raise(inner: str) -> str:
    """The inside of a superscript: numbers become raised digits, anything else stays."""
    inner = _TAG.sub("", inner)
    return inner.strip().translate(_SUP) if re.fullmatch(_SUP_LIST, inner) else inner


def _inline_markdown(text: str, links: list, definitions: dict, captions: list | None = None) -> str:
    """Turn one line of markdown into the text a reader sees."""

    def image(m):
        if captions is not None and m[1].strip():
            captions.append(m[1])
        return ""

    text = re.sub(r"!\[((?:[^\[\]]|\[[^\]]*\])*)\]\([^()]*(?:\([^()]*\))?[^()]*\)", image, text)

    def keep(label, url):
        number = re.fullmatch(r"\^?(\d+)\^?", label.strip())
        if url.startswith("#") and number:
            return f"[{number[1]}]"              # a link to a note or entry is a numbered citation
        return _mark_link(links, label, url)

    text = re.sub(r"(?is)<a\b[^>]*?\bhref\s*=\s*[\"']([^\"']*)[\"'][^>]*>(.*?)</a>", lambda m: keep(m[2], m[1]), text)
    text = re.sub(r"(?<!\\)\[((?:[^\[\]]|\[[^\]]*\])*)\]\(\s*<?((?:[^()\s]|\([^()\s]*\))*)>?"
                  r"(?:\s+\"[^\"]*\")?\s*\)", lambda m: keep(m[1], m[2]), text)
    # Only a link whose name is defined is a link; "[1][2]" is two citations.
    text = re.sub(r"(?<![\\\]])\[([^\[\]^@][^\[\]]*)\]\[([^\]]*)\]",
                  lambda m: keep(m[1], definitions[(m[2] or m[1]).lower()])
                  if (m[2] or m[1]).lower() in definitions else m[0], text)
    for m in re.finditer(r"(?<![\\\]\d])\[([^\[\]^@]*[^\d\s\[\]][^\[\]]*)\]\[([^\]]*)\]", text):
        links.append((m[1], "undefined:" + m[2]))        # written as a link to a name nothing defines
    text = re.sub(r"<(https?://[^>\s]+)>", r"\1", text)
    text = re.sub(r"<sup\b[^>]*>(.*?)</sup>", lambda m: _raise(m[1]), text)
    text = re.sub(r"(?<![\[\\])\^(" + _SUP_LIST + r")\^", lambda m: _raise(m[1]), text)
    text = re.sub(r"</?q>", '"', text)
    text = re.sub(r"``(?!`)(.+?)''", "\u201c\\1\u201d", text)
    text = re.sub(r"(?<!`)`([^`]+)`(?!`)",
                  lambda m: f"\u201c{m[1]}\u201d" if len(m[1].split()) >= 3 else m[1], text)
    text = _TAG.sub(lambda m: " " if re.match(r"</?([a-z0-9]+)", m[0].lower())[1] in _APART else "", text)
    text = re.sub(r"(?<!\\)(\*{1,3}|`+)(?=\S)(.+?)(?<=\S)\1", r"\2", text)
    text = re.sub(r"(?<![\w\\])(_{1,3})(?=\S)(.+?)(?<=\S)\1(?!\w)", r"\2", text)
    return html.unescape(re.sub(r"\\([\\`*_{}\[\]()#+\-.!>@])", r"\1", text))


_DEFINITION = re.compile(r"^\s{0,3}\[([^\]^]+)\]:\s+<?([^\s>]*[./#:][^\s>]*)>?"
                         r"(?:\s+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?\s*$")


def _quote_blocks(text: str) -> str:
    """<blockquote> and LaTeX quote environments as "> " lines, keeping the line count."""
    def quoted(m):
        return "\n".join("> " + line if line.strip() else line for line in m["inner"].split("\n"))
    text = re.sub(r"(?is)<blockquote\b[^>]*>(?P<inner>.*?)</blockquote>", quoted, text)
    return re.sub(r"(?s)\\begin\{(quote|quotation|displayquote)\}(?P<inner>.*?)\\end\{\1\}", quoted, text)


def _read_text_paper(text: str, markdown: bool) -> list[Para]:
    # HTML comments are not visible; blank them but keep the line count.
    if markdown:
        text = re.sub(r"<!--.*?-->", lambda m: "\n" * m[0].count("\n"), text, flags=re.S)
        text = _quote_blocks(text)
    raw = text.split("\n")
    definitions = {}
    if markdown:
        for line in raw:
            m = _DEFINITION.match(line)
            if m:
                definitions[m[1].lower()] = m[2]
    paras: list[Para] = []
    current: Para | None = None
    fenced = False

    captions: list[Para] = []

    def add(para, number, line, indented):
        alts: list = []
        para.lines.append((number, _inline_markdown(line, para.links, definitions, alts)
                           if markdown else line.strip(), indented))
        for alt in alts:
            seen = Para(number)
            seen.lines.append((number, _inline_markdown(alt, seen.links, definitions), False))
            captions.append(seen)

    inline_notes: list[Para] = []

    def note(match, number):
        fid = f"inline{len(inline_notes) + 1}"
        para = Para(number, "footnote", fid=fid)
        para.lines.append((number, _inline_markdown(match, para.links, definitions), False))
        inline_notes.append(para)
        return f"[^{fid}]"

    for number, line in enumerate(raw, 1):
        if markdown and not fenced:
            line = re.sub(r"\^\[((?:[^\[\]]|\[[^\]]*\](?:\([^)]*\))?)*)\]", lambda m: note(m[1], number), line)
        stripped = line.strip()
        if markdown and re.match(r"^\s*(```|~~~)", line):
            fenced, current = not fenced, None
            continue
        if not stripped:
            if not (current and current.kind == "footnote"):
                current = None
            continue
        indented = line[:1] in (" ", "\t")
        if markdown and not fenced:
            if _DEFINITION.match(line):
                continue
            m = re.match(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$", line)
            if m:
                head = Para(number, "heading", level=len(m[1]))
                add(head, number, m[2], False)
                paras.append(head)
                current = None
                continue
            if re.match(r"^\s{0,3}(=+|-+)\s*$", line) and current and current.kind == "body" \
                    and len(current.lines) == 1:
                current.kind, current.level = "heading", 1 if "=" in line else 2
                current = None
                continue
            if re.match(r"^\s{0,3}([-*_])(\s*\1){2,}\s*$", line) or re.match(r"^\s*\|?[\s:|-]+\|[\s:|-]*$", line):
                current = None
                continue
        m = re.match(r"^\s{0,3}\[\^([^\]]+)\]:\s*(.*)$", line)
        if m:
            current = Para(number, "footnote", fid=m[1])
            paras.append(current)
            add(current, number, m[2], False)
            continue
        if current and current.kind == "footnote":
            if indented:
                add(current, number, stripped, True)
                continue
            current = None
        if _REF_HEADING.match(stripped.strip("*_")):
            head = Para(number, "heading", level=2)
            add(head, number, stripped, False)
            paras.append(head)
            current = None
            continue
        if markdown and stripped.startswith(">"):
            body = re.sub(r"^\s*(>\s?)+", "", line)
            if not body.strip():
                current = None
                continue
            if not (current and current.kind == "quote"):
                current = Para(number, "quote")
                paras.append(current)
            add(current, number, body, False)
            continue
        if markdown and stripped.startswith("|"):
            row = Para(number)
            add(row, number, " | ".join(c.strip() for c in stripped.strip("|").split("|")), False)
            paras.append(row)
            current = None
            continue
        listing = paras and re.match(r"^\s*([-*+]|\d+[.)])\s", raw[paras[-1].line - 1] if paras[-1].line else "")
        if markdown and not fenced and current is None and re.match(r"^( {4}|\t)", line) and not listing \
                and not re.match(r"^([-*+]|\d+[.)])\s", stripped):
            current = Para(number, "quote")             # an indented block
            paras.append(current)
            add(current, number, stripped, False)
            continue
        if markdown and current is None and re.match(r"^([*_])(?![*_\s]).*[^*_\s]\1\.?$", stripped) \
                and len(stripped.split()) >= 4:
            current = Para(number, "quote")             # a paragraph all in italics
            paras.append(current)
            add(current, number, stripped, False)
            current = None
            continue
        if current is None or current.kind == "quote" or (markdown and re.match(r"^([-*+]|\d+[.)])\s", stripped)):
            current = Para(number)
            paras.append(current)
        add(current, number, line.rstrip(), indented)
    return sorted(paras + captions, key=lambda p: p.line) + inline_notes


class _HTMLPaper(HTMLParser):
    BLOCK = {"address", "article", "aside", "blockquote", "br", "caption", "dd", "div", "dl", "dt",
             "figcaption", "figure", "footer", "header", "hr", "li", "main", "nav", "ol", "p", "pre",
             "section", "table", "tbody", "thead", "tfoot", "tr", "ul", "body",
             "h1", "h2", "h3", "h4", "h5", "h6"}
    HIDDEN = {"script", "style", "template", "title"}
    VOID = {"br", "hr", "img", "meta", "link", "input", "wbr", "source", "area", "col", "base"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.paras: list[Para] = []
        self.parts: list[str] = []
        self.links: list = []
        self.stack: list = []          # (tag, footnote id or None)
        self.line = 1
        self.hidden = self.quoted = self.skip_anchor = 0
        self.level = 0
        self.link = None
        self.raised: list = []
        self.also: list = []           # what the next paragraph carries that is not plain text
        self.pictures: list = []
        self.hidden_tag = ""
        self.view: list = []           # the same words with their tables, lists and headings

    def flush(self):
        text = " ".join("".join(self.parts).split())
        if re.sub("[\U000F0000-\U0010FFFD]", "", text).strip():
            fid = next((f for _, f in reversed(self.stack) if f), None)
            footer = any(t == "footer" for t, _ in self.stack)
            kind = "footnote" if fid else "heading" if self.level else "header" if footer \
                else "quote" if self.quoted else "body"
            self.paras.append(Para(self.line, kind, [(self.line, text, False)], self.links,
                                   fid, self.level, also=self.also, pictures=self.pictures,
                                   view="".join(self.view)))
            self.also, self.pictures, self.links, self.view = [], [], [], []
        self.parts = []

    def finish(self):
        self.flush()
        if self.also or self.pictures or self.links:
            if not self.paras:
                self.paras.append(Para(1, "body", [(1, "(no text)", False)]))
            self.paras[-1].also += self.also
            self.paras[-1].pictures += self.pictures
        if self.paras:
            self.paras[-1].view += "".join(self.view)

    def handle_comment(self, data):
        self.also.append("comment: " + data)

    def handle_decl(self, decl):
        if not decl.lower().startswith("doctype"):
            self.also.append("declaration: " + decl)

    def handle_pi(self, data):
        self.also.append("instruction: " + data)

    def unknown_decl(self, data):
        self.also.append("declaration: " + data)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if self.is_tag(tag) and tag not in self.VOID:
            self.handle_endtag(tag)

    @staticmethod
    def is_tag(tag):
        return tag in _TAG_NAMES or re.fullmatch(r"[a-z][a-z0-9]*-[a-z0-9-]+", tag) is not None

    def handle_starttag(self, tag, attrs):
        if not self.is_tag(tag):                 # not markup: the writer's own words
            self.handle_data(self.get_starttag_text())
            return
        attrs = dict(attrs)
        for key, value in attrs.items():
            if key in _MARKUP_ATTRS or key in ("alt", "title", "aria-label") or not (value or "").strip():
                continue
            if key == "src" and tag == "img":
                self.also.append(f"picture address: {value}")
            elif key in ("href", "src", "cite", "action", "data", "poster", "xlink:href"):
                self.also.append(f"link: {value}")
            else:
                self.also.append(f"{tag} {key}: {value}")
        if tag in ("img", "svg", "object", "iframe", "canvas", "video", "embed"):
            self.pictures.append(attrs.get("alt") or attrs.get("src") or attrs.get("data") or tag)
        if tag in self.HIDDEN:
            self.hidden += 1
            self.hidden_tag = tag
            return
        if tag in ("td", "th") and "".join(self.parts).strip():
            self.parts.append(" | ")
        elif tag in _APART:
            self.parts.append(" ")
        if tag in self.BLOCK:
            self.flush()
        for key in ("alt", "title", "aria-label") + (("value",) if tag == "input" else ()):
            if (attrs.get(key) or "").strip() and attrs.get("type") != "hidden":
                line = self.getpos()[0]
                self.paras.append(Para(line, "body", [(line, " ".join(attrs[key].split()), False)]))
        if tag == "sup":
            self.raised.append(len(self.parts))
        if tag not in self.VOID and re.search(r"(?i)quot", attrs.get("class") or "") and tag != "blockquote":
            self.flush()
            self.quoted += 1
            self.classed = getattr(self, "classed", []) + [tag]
        fid = None
        m = re.match(r"^(?:.*[-_])?(?:fn|footnote)[-_:]?(\d+)$", attrs.get("id") or "")
        if m and tag in {"li", "div", "p", "aside"}:
            fid = m[1]
        if tag not in self.VOID:
            self.stack.append((tag, fid))
        shown = "".join(f' {k}="{v}"' for k, v in attrs.items() if v and (k not in _MARKUP_ATTRS or k in (
            "colspan", "rowspan", "start", "value", "type")) and not (k == "href" and v.startswith("#")))
        if tag == "sup":
            self.above = len(self.view)
        elif shown or tag in self.BLOCK | _APART:
            self.view.append(f"<{tag}{shown}>")
        if tag == "blockquote":
            self.quoted += 1
        elif re.fullmatch(r"h[1-6]", tag):
            self.level = int(tag[1])
        elif tag == "q":
            self.parts.append("\u201c")
        elif tag == "a":
            href = attrs.get("href") or ""
            marker = re.match(r"^#(?:.*[-_])?(?:fn|footnote)[-_:]?(\d+)$", href)
            if marker and "fnref" not in href:
                self.parts.append(f"[^{marker[1]}]")
                self.skip_anchor += 1
            elif "fnref" in href or "footnote-back" in (attrs.get("class") or ""):
                self.skip_anchor += 1
            else:
                self.link = (len(self.parts), href)
        if not self.parts:
            self.line = self.getpos()[0]

    def handle_endtag(self, tag):
        if not self.is_tag(tag):
            self.handle_data(f"</{tag}>")
            return
        if tag in self.HIDDEN:
            self.hidden = max(0, self.hidden - 1)
            return
        if tag == "sup":
            self.view[self.above:] = [_raise("".join(self.view[self.above:]))]
        elif tag in self.BLOCK | _APART:
            self.view.append(f"</{tag}>")
        if tag in _APART and tag not in self.BLOCK:
            self.parts.append(" ")
        if tag == "q":
            self.parts.append("\u201d")
        if tag == "sup" and self.raised:
            at = self.raised.pop()
            if at <= len(self.parts):
                self.parts[at:] = [_raise("".join(self.parts[at:]))]
        if tag == "cite":
            said = re.sub("[\U000F0000-\U0010FFFD]", "", "".join(self.parts)).strip()
            self.links.append((said[-60:] or "cite", "cite:"))
        if getattr(self, "classed", []) and self.classed[-1] == tag:
            self.flush()
            self.classed.pop()
            self.quoted = max(0, self.quoted - 1)
        if tag == "a":
            if self.skip_anchor:
                self.skip_anchor -= 1
            elif self.link:
                label = "".join(self.parts[self.link[0]:]).strip()
                number = re.fullmatch(r"[\[(]?(\d+[a-z]?)[\])]?", label)
                if self.link[1].startswith("#") and number:
                    self.parts[self.link[0]:] = [f"[{number[1]}]"]
                elif label:
                    self.parts[self.link[0]:] = [_mark_link(self.links, "".join(self.parts[self.link[0]:]),
                                                            self.link[1])]
                elif self.link[1]:
                    self.parts.append(" " + _mark_link(self.links, "[link]", self.link[1]))
                self.link = None
        if tag in self.BLOCK:
            self.flush()
            if self.paras:               # an end, and empty cells before it, stay with what they close
                self.paras[-1].view += "".join(self.view)
                self.view = []
        if any(t == tag for t, _ in self.stack):
            while self.stack and self.stack.pop()[0] != tag:
                pass
        if tag == "blockquote":
            self.quoted = max(0, self.quoted - 1)
        elif re.fullmatch(r"h[1-6]", tag):
            self.level = 0

    def handle_data(self, data):
        if not self.hidden:
            self.view.append(data)
        if self.hidden or self.skip_anchor:
            if data.strip():
                self.also.append(f"{self.hidden_tag if self.hidden else 'note mark'} text: {data.strip()}")
            return
        if not self.parts:
            self.line = self.getpos()[0]
        self.parts.append(data)


_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
# Parts that hold settings and styles, not words of the paper.
_NOT_TEXT = re.compile(r"word/(?:styles|stylesWithEffects|numbering|settings|fontTable|webSettings|people|theme/|"
                       r"glossary/|commentsExtended|commentsIds|commentsExtensible)")
_LAYOUT = {"posOffset", "align", "pctWidth", "pctHeight", "pctPosHOffset", "pctPosVOffset"}
_SHOWN_ATTRS = {"descr", "title", "alt", "string", "tooltip", "instr"}


def _local(name: str) -> str:
    return name.rsplit("}", 1)[-1]


def _part_text(root) -> list[str]:
    """Every word one XML part of a .docx file holds, a paragraph at a time."""
    out, done = [], set()
    for el in root.iter():
        if _local(el.tag) == "p":
            for kind in (("t", "tab", "br", "cr"), ("instrText",), ("delText",)):
                words = "".join((x.text or "") if _local(x.tag) in ("t", "instrText", "delText") else " "
                                for x in el.iter() if _local(x.tag) in kind and x not in done)
                if words.strip():
                    out.append(words)
            done.update(x for x in el.iter() if _local(x.tag) in ("t", "instrText", "delText"))
        elif el not in done and (el.text or "").strip() and _local(el.tag) not in _LAYOUT:
            out.append(el.text)
        out += [v for k, v in el.attrib.items() if _local(k) in _SHOWN_ATTRS and v.strip()]
    return out


def _docx_parts(path: Path):
    """(XML parts that can hold words, {part: {id: (target, external)}})."""
    parts, rels = {}, {}
    with zipfile.ZipFile(path) as z:
        for name in z.namelist():
            if name.startswith("word/") and name.endswith(".rels"):
                owner = name.replace("_rels/", "")[:-5]
                rels[owner] = {e.get("Id"): (e.get("Target") or "", e.get("TargetMode") == "External")
                               for e in ElementTree.fromstring(z.read(name))}
            elif name.startswith("word/") and name.endswith(".xml") and not _NOT_TEXT.match(name):
                parts[name] = ElementTree.fromstring(z.read(name))
    return parts, rels


def _part_name(target: str) -> str:
    return target.lstrip("/") if target.startswith("/") else "word/" + target.replace("../", "")


def _docx_extras(node, owner: str, parts: dict, rels: dict, used: set):
    """(what one paragraph carries besides its visible words, its pictures)."""
    also, pictures, fields, deleted = [], [], [], []
    mine = rels.get(owner, {})
    for el in node.iter():
        tag = _local(el.tag)
        if el.tag == "{http://schemas.openxmlformats.org/drawingml/2006/main}t" and (el.text or "").strip():
            also.append(f"picture or drawing text: {el.text}")
        elif tag == "instrText":
            fields.append(el.text or "")
        elif tag == "delText":
            deleted.append(el.text or "")
        elif tag == "commentReference" and "word/comments.xml" in parts:
            for note in parts["word/comments.xml"]:
                if any(_local(k) == "id" and v in [x for a, x in el.attrib.items() if _local(a) == "id"]
                       for k, v in note.attrib.items()):
                    also.append("comment: " + " ".join(_part_text(note)))
                    used.add("word/comments.xml")
        elif tag == "drawing" and any(_local(x.tag) == "blip" for x in el.iter()):
            named = [x.get("descr") or x.get("name") for x in el.iter() if _local(x.tag) == "docPr"]
            pictures.append(next(iter(filter(None, named)), "picture"))
        elif tag in ("imagedata", "object"):
            pictures.append("picture")
        for key, value in el.attrib.items():
            if _local(key) == "instr":
                fields.append(value)
            elif _local(key) in _SHOWN_ATTRS and value.strip():
                also.append(f"picture or drawing text: {value}")
            elif key.startswith(_REL_NS) and value in mine:
                target, external = mine[value]
                used.add((owner, value))
                if external:
                    also.append(f"link: {target}")
                elif _part_name(target) in parts:
                    name = _part_name(target)
                    used.add(name)
                    what = "chart" if "chart" in name else "SmartArt" if "diagram" in name else "linked part"
                    also.append(f"{what} text: " + " ".join(_part_text(parts[name])))
    code = "".join(fields)
    if code.strip():
        also.append("field code: " + code)
        also += [f"link: {u}" for u in re.findall(r"HYPERLINK\s+\"([^\"]+)\"", code)]
    if "".join(deleted).strip():
        also.append("deleted text: " + "".join(deleted))
    return list(dict.fromkeys(also)), pictures


def _read_docx(path: Path) -> list[Para]:
    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    r_id = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
    try:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            parts = {n: ElementTree.fromstring(z.read(n)) for n in
                     ["word/document.xml", "word/footnotes.xml", "word/endnotes.xml",
                      "word/_rels/document.xml.rels", "word/_rels/footnotes.xml.rels",
                      "word/numbering.xml"]
                     + sorted(x for x in names if re.match(r"word/(header|footer)\d*\.xml$", x))
                     if n in names}
        every, every_rels = _docx_parts(path)
    except (OSError, zipfile.BadZipFile, ElementTree.ParseError, RuntimeError) as exc:
        raise InputError(f"could not read this .docx file: {exc}") from None
    if "word/document.xml" not in parts:
        raise InputError("this .docx file has no document text")
    if parts["word/document.xml"].find(f".//{w}altChunk") is not None:
        raise InputError("this .docx file embeds another document that cannot be read; "
                         "open it in a word processor and save it again")

    def rels(name):
        root = parts.get(name)
        return {} if root is None else {e.get("Id"): e.get("Target") for e in root}

    def walk(node, out, links, urls):
        for child in node:
            tag = child.tag
            if tag in (w + "del", w + "moveFrom", w + "instrText", w + "pPr", w + "txbxContent"):
                continue
            if tag == w + "r":
                sup = child.find(f"{w}rPr/{w}vertAlign")
                raised = sup is not None and sup.get(w + "val") == "superscript"
                marked = child.find(f"{w}rPr/{w}rStyle")
                raised = raised or (marked is not None
                                    and re.search(r"(?i)(foot|end)note ?ref", marked.get(w + "val") or "") is not None)
                for el in child:
                    if el.tag in (w + "t", "{http://schemas.openxmlformats.org/officeDocument/2006/math}t"):
                        text = el.text or ""
                        out.append(_raise(text) if raised else text)
                    elif el.tag in (w + "tab", w + "br", w + "cr"):
                        out.append(" ")
                    elif el.tag == w + "noBreakHyphen":
                        out.append("-")
                    elif el.tag == w + "footnoteReference":
                        out.append(f"[^{el.get(w + 'id')}]")
                    elif el.tag == w + "endnoteReference":
                        out.append(f"[^e{el.get(w + 'id')}]")
                    elif el.tag not in (w + "rPr", w + "drawing", w + "pict", w + "object"):
                        walk([el], out, links, urls)
                continue
            if tag == w + "hyperlink":
                start = len(out)
                walk(child, out, links, urls)
                url = urls.get(child.get(r_id))
                label = "".join(out[start:]).strip()
                if url and label:
                    out[start:] = [_mark_link(links, "".join(out[start:]), url)]
                continue
            if tag == "{http://schemas.openxmlformats.org/officeDocument/2006/math}t":
                out.append(child.text or "")
                continue
            walk(child, out, links, urls)

    decimal = set()
    numbering = parts.get("word/numbering.xml")
    if numbering is not None:
        formats = {a.get(w + "abstractNumId"): a.find(f"{w}lvl/{w}numFmt")
                   for a in numbering.findall(w + "abstractNum")}
        for num in numbering.findall(w + "num"):
            of = num.find(w + "abstractNumId")
            fmt = formats.get(of.get(w + "val")) if of is not None else None
            if fmt is not None and fmt.get(w + "val") == "decimal":
                decimal.add(num.get(w + "numId"))
    paras: list[Para] = []

    used: set = set()
    view: list = []

    def paragraph(node, number, urls, owner, kind=None, fid=None):
        out, links = [], []
        walk(node, out, links, urls)
        also, pictures = _docx_extras(node, owner, every, every_rels, used)
        text = " ".join("".join(out).split())
        if not text:
            if not (also or pictures):
                return
            text = "(no text)"
        style = node.find(f"{w}pPr/{w}pStyle")
        style = (style.get(w + "val") if style is not None else "") or ""
        indent = node.find(f"{w}pPr/{w}ind")
        left = 0
        if indent is not None:
            left = indent.get(w + "left") or indent.get(w + "start") or "0"
            left = int(left) if left.lstrip("-").isdigit() else 0
        level = 0
        if not kind:
            kind = "body"
            heading = re.match(r"(?i)heading\s*(\d)", style)
            if heading or style.lower() in ("title", "subtitle"):
                kind, level = "heading", int(heading[1]) if heading else 1
            elif _REF_HEADING.match(text):
                kind, level = "heading", 2
            elif re.search(r"(?i)quot|block", style) or (left >= 360 and node.find(f"{w}pPr/{w}numPr") is None):
                kind = "quote"
        num = node.find(f"{w}pPr/{w}numPr/{w}numId")
        deep = node.find(f"{w}pPr/{w}numPr/{w}ilvl")
        how = (f' style="{style}"' if style else "") + (f" indent={left}" if left else "") \
            + ("" if num is None else f" list level={0 if deep is None else deep.get(w + 'val')}")
        how += " numbered" if num is not None and num.get(w + "val") in decimal else ""
        line = f"[^{fid}]: {text}" if fid else f"<p{how}>{text}</p>"
        paras.append(Para(number, kind, [(number, text, False)], links, fid, level,
                          num is not None and num.get(w + "val") in decimal, also=also, pictures=pictures,
                          view="".join(view) + line + "\n"))
        view.clear()

    urls = rels("word/_rels/document.xml.rels")
    up = {child: el for el in parts["word/document.xml"].iter() for child in el}
    tables = {w + "tbl": "table", w + "tr": "tr", w + "tc": "td"}
    within: list = []

    def close(ended):                    # a table's end belongs with its last words, not the next section
        if ended and paras:
            paras[-1].view += "".join(view) + "".join(f"</{tables[e.tag]}>\n" for e in reversed(ended))
            view.clear()

    for number, node in enumerate(parts["word/document.xml"].iter(w + "p"), 1):
        chain, el = [], node
        while el in up:
            el = up[el]
            if el.tag in tables:
                chain.insert(0, el)
        same = next((n for n, (a, b) in enumerate(zip(within, chain)) if a is not b), min(len(within), len(chain)))
        close(within[same:])
        for el in chain[same:]:
            span, merged = el.find(f"{w}tcPr/{w}gridSpan"), el.find(f"{w}tcPr/{w}vMerge")
            view.append(f"<{tables[el.tag]}" + (f" colspan={span.get(w + 'val')}" if span is not None else "")
                        + (" continues-the-cell-above" if merged is not None and merged.get(w + "val") != "restart"
                           else "") + ">")
        within = chain
        paragraph(node, number, urls, "word/document.xml")
    close(within)
    if paras:
        paras[-1].view += "".join(view)
    view.clear()
    for name in sorted(parts):
        if re.match(r"word/(header|footer)\d*\.xml$", name):
            used.add(name)
            for node in parts[name].iter(w + "p"):
                paragraph(node, 0, {}, name, "header")
    note_urls = rels("word/_rels/footnotes.xml.rels")
    for name, tag, prefix in (("word/footnotes.xml", "footnote", ""), ("word/endnotes.xml", "endnote", "e")):
        if name not in parts:
            continue
        for note in parts[name].findall(w + tag):
            if note.get(w + "type") not in (None, "normal"):
                continue
            for node in note.iter(w + "p"):
                paragraph(node, 0, note_urls, f"word/{tag}s.xml", "footnote", prefix + note.get(w + "id"))
    # Whatever no paragraph points at is still in the file.
    spare = [f"elsewhere in the file ({name[5:]}): " + " ".join(_part_text(root))
             for name, root in sorted(every.items())
             if name not in used and name not in ("word/document.xml", "word/footnotes.xml", "word/endnotes.xml")
             and _part_text(root)]
    spare += [f"link: {target}" for owner, rows in every_rels.items() for rid, (target, external) in rows.items()
              if external and (owner, rid) not in used
              and not any(f"link: {target}" in p.also or any(u == target for _, u in p.links) for p in paras)]
    if spare:
        if not paras:
            paras.append(Para(1, "body", [(1, "(no text)", False)]))
        paras[0].also += spare
    return paras


_WIDE = str.maketrans("\uff08\uff09\uff3b\uff3d\uff0c", "()[],")


def _visible(text: str) -> str:
    """Invisible characters out; full-width brackets and commas as plain ones."""
    return "".join(c for c in text if unicodedata.category(c) != "Cf").translate(_WIDE)


def read_paper(path: Path) -> list[Para]:
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED:
        raise InputError(f"cannot read a {suffix or 'file without an ending'} paper; "
                         "use .md, .txt, .html or .docx")
    if not path.is_file():
        raise InputError(f"no such paper: {path.name}")
    if suffix == ".docx":
        paras = _read_docx(path)
    else:
        try:
            text = path.read_bytes().decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        except (OSError, UnicodeDecodeError) as exc:
            raise InputError(f"could not read the paper as UTF-8 text: {exc}") from None
        if suffix in (".html", ".htm"):
            parser = _HTMLPaper()
            parser.feed(text)
            parser.close()
            parser.finish()
            if parser.hidden or parser.rawdata.strip():
                raise InputError("the HTML has a part that is never closed, so some text cannot be read")
            paras = parser.paras
        else:
            paras = _read_text_paper(text, suffix == ".md")
    for para in paras:
        para.lines = [(n, _visible(t), ind) for n, t, ind in para.lines]
        _place(para)
    if not any(p.text for p in paras):
        raise InputError("the paper has no readable text")
    return paras


class _Everything(HTMLParser):
    """Every word of an HTML file, filtered as little as possible, to check nothing was dropped."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list = []

    APART = _HTMLPaper.BLOCK | _HTMLPaper.HIDDEN | _APART

    def handle_starttag(self, tag, attrs):
        if not _HTMLPaper.is_tag(tag):
            self.out.append(self.get_starttag_text())
            return
        if tag in self.APART:
            self.out.append(" ")
        for key, value in attrs:
            if key not in _MARKUP_ATTRS and value and not (tag == "a" and key == "href" and value.startswith("#")):
                self.out.append(f" {value} ")

    def handle_endtag(self, tag):
        if tag in self.APART:
            self.out.append(" ")

    def handle_data(self, data):
        self.out.append(data)

    def handle_comment(self, data):
        self.out.append(f" {data} ")

    handle_pi = unknown_decl = handle_comment

    def handle_decl(self, decl):
        if not decl.lower().startswith("doctype"):
            self.handle_comment(decl)


class _Seen(_Everything):
    """Only the words an HTML page puts on the screen."""

    hidden = 0

    def handle_starttag(self, tag, attrs):
        self.hidden += tag in _HTMLPaper.HIDDEN
        super().handle_starttag(tag, [])

    def handle_endtag(self, tag):
        self.hidden -= tag in _HTMLPaper.HIDDEN
        super().handle_endtag(tag)

    def handle_data(self, data):
        if not self.hidden:
            self.out.append(data)

    def handle_comment(self, data):
        pass


def _seen_text(path: Path) -> str:
    """The text a Word or HTML paper shows, every copy of every word, for counting."""
    if path.suffix.lower() != ".docx":
        parser = _Seen()
        parser.feed(path.read_bytes().decode("utf-8-sig"))
        parser.close()
        return "".join(parser.out)
    out = []
    for name, root in _docx_parts(path)[0].items():
        if re.match(r"word/(document|footnotes|endnotes|header\d*|footer\d*)\.xml$", name):
            gone = {x for el in root.iter() if _local(el.tag) in ("del", "moveFrom") for x in el.iter()}
            for el in root.iter():
                tag = _local(el.tag)
                if el not in gone:
                    out.append(el.text or "" if tag == "t" else "-" if tag == "noBreakHyphen"
                               else " " if tag in ("p", "tab", "br", "cr") else "")
    return "".join(out)


def _unmarked_up(view: str) -> str:
    """A section of markup as the words alone."""
    apart = _HTMLPaper.BLOCK | _APART
    tag = r"""</?([a-zA-Z][\w-]*)(?:\s+[^\s"'<>=/,]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'<>]+))?)*\s*/?>"""
    return re.sub(r"\[\^[^\]]*\]", " ", re.sub(tag, lambda m: " " if m[1].lower() in apart else "", view))


def file_words(path) -> list[str]:
    """The words and addresses that are in the file, read a second, blunter way."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".docx":
        parts, rels = _docx_parts(path)
        texts = [t for root in parts.values() for t in _part_text(root)]
        texts += [target for rows in rels.values() for target, external in rows.values() if external]
        with zipfile.ZipFile(path) as z:                 # list labels such as "Keller %1"
            if "word/numbering.xml" in z.namelist():
                labels = [v for el in ElementTree.fromstring(z.read("word/numbering.xml")).iter()
                          if _local(el.tag) == "lvlText" for k, v in el.attrib.items() if _local(k) == "val"]
                texts += [w for v in labels for w in re.findall(r"[^\W\d_]{2,}", v)]
    else:
        text = path.read_bytes().decode("utf-8-sig")
        if suffix in (".html", ".htm"):
            parser = _Everything()
            parser.feed(text)
            parser.close()
            texts = ["".join(parser.out)]
        else:
            texts = [text]
    return list(dict.fromkeys(paper_held.squash(_visible(" ".join(texts))).split()))


# ---- names and references --------------------------------------------------

_PARTICLES = {"van", "von", "de", "der", "den", "du", "da", "di", "la", "le", "al", "el", "ibn", "bin",
              "abu", "ter", "ten"}
_LINKING = {"of", "for", "the", "on"}
# Words that look like an author in "(Word 12)" but are not, unless a listed entry says so.
_NOT_AUTHORS = set("""january february march april may june july august september october november
december spring summer autumn fall winter figure fig table chapter section appendix part book vol
volume act article page line note equation step phase type level day year age circa ca born died
reigned bc bce ad ce ah in since after before around by from until the a an and see commune war
revolution strike council treaty battle congress union party empire dynasty conference synod rising
massacre riot movement law reform caliphate convention monday tuesday wednesday thursday friday saturday sunday""".split())
# Scripture names are also people's names, so a number after one is read as scripture
# only when that book has such a chapter (and verse). Book: chapters.
_SCRIPTURE = {name: int(count) for name, count in (pair.split(":") for pair in """
surah:114 sura:114 quran:114 qur'an:114 genesis:50 gen:50 exodus:40 exod:40 leviticus:27 lev:27
numbers:36 num:36 deuteronomy:34 deut:34 joshua:24 josh:24 judges:21 judg:21 ruth:4 samuel:31 sam:31
kings:22 kgs:22 chronicles:36 chr:36 ezra:10 nehemiah:13 neh:13 esther:10 job:42 psalm:151 psalms:151
ps:151 proverbs:31 prov:31 ecclesiastes:12 eccl:12 isaiah:66 isa:66 jeremiah:52 jer:52 lamentations:5
lam:5 ezekiel:48 ezek:48 daniel:14 dan:14 hosea:14 hos:14 joel:4 amos:9 obadiah:1 obad:1 jonah:4
micah:7 mic:7 nahum:3 habakkuk:3 hab:3 zephaniah:3 zeph:3 haggai:2 hag:2 zechariah:14 zech:14
malachi:4 mal:4 matthew:28 matt:28 mark:16 luke:24 john:21 acts:28 romans:16 rom:16 corinthians:16
cor:16 galatians:6 gal:6 ephesians:6 eph:6 philippians:4 phil:4 colossians:4 col:4 thessalonians:5
thess:5 timothy:6 tim:6 titus:3 philemon:1 phlm:1 hebrews:13 heb:13 james:5 peter:5 pet:5 jude:1
revelation:22 rev:22""".split())}
_ONE_CHAPTER = {"obadiah": 21, "obad": 21, "philemon": 25, "phlm": 25, "jude": 25, "john": 15}
_PASSAGE = re.compile(r"^(?:([1-4])\s*)?([^\W\d_][\w'\u2019]*)\.?\s+(\d+)(?::(\d+)(?:\s*[-\u2013]\s*\d+(?::\d+)?)?)?"
                      r"(?:\s*,\s*\d+)*$")


def _scripture(part: str) -> bool:
    """Is this a chapter or verse that the named book can have?"""
    m = _PASSAGE.match(part)
    if not m:
        return False
    ordinal, book, chapter, verse = m[1], m[2].lower().replace("\u2019", "'"), int(m[3]), int(m[4] or 0)
    if book not in _SCRIPTURE or verse > 286:
        return False
    if 0 < chapter <= _SCRIPTURE[book]:
        return True
    # A book of one chapter is cited by verse alone: (Jude 6), (3 John 4).
    single = book in _ONE_CHAPTER and (book != "john" or ordinal in ("2", "3"))
    return single and not verse and 0 < chapter <= _ONE_CHAPTER[book]


def _unaccented(text: str) -> str:
    """Accents dropped and case kept, so that "A smith" is not the author Smith."""
    return "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c))


def plain(text: str) -> str:
    """For matching names and titles only; never used to match quotations."""
    text = unicodedata.normalize("NFD", text)
    text = "".join(c for c in text if not unicodedata.combining(c) and c not in "\u02bf\u02be")
    return " ".join(text.replace("\u2019", "'").casefold().split())


def _is_name(name: str) -> bool:
    words = name.split()
    if not words or len(words) > 6:
        return False
    capitals = 0
    for word in words:
        core = re.sub(r"^(al|el)-", "", word.strip("\u02bf\u02be'\u2019."))
        core = core.lstrip("\u02bf\u02be'\u2019")
        if ":" in word:
            return False
        if word.lower() in _PARTICLES or word in _LINKING:
            continue
        core = re.sub(r"^[dlO]['\u2019](?=[A-Z])", "", core)
        if not core or not (core[0].isupper() or unicodedata.category(core[0]) == "Lo") \
                or any(c.isdigit() for c in core):
            return False
        capitals += 1
    return capitals > 0


def split_names(text: str) -> tuple[list[str], bool] | None:
    """'Smith, Jones, & Lee' or 'Smith et al.' as (names, et_al); None if not names."""
    text = text.strip(" ,")
    etal = bool(re.search(r"\bet al\b\.?", text))
    text = re.sub(r",?\s*\bet al\b\.?", "", text)
    names = [n.strip() for n in re.split(r"\s*,\s*(?:and\s+|&\s*)?|\s+(?:and|&)\s+", text) if n.strip()]
    names = [re.sub(r"['\u2019]s$", "", n) for n in names]
    if not names or not all(_is_name(n) for n in names):
        return None
    return names, etal


def _surname(author: str) -> str:
    author = author.strip(" .,;")
    if "," in author:
        return author.split(",")[0].strip()
    words = [x for x in author.split() if x.rstrip(".").lower() not in ("jr", "sr", "ii", "iii", "iv")]
    if not words:
        return author
    start = len(words) - 1
    while start and words[start - 1].lower() in _PARTICLES:
        start -= 1
    return " ".join(words[start:])


def _short_id(prefix: str, *parts) -> str:
    return prefix + "-" + hashlib.sha256("\x1f".join(map(str, parts)).encode()).hexdigest()[:8]


def _norm_url(url: str) -> str:
    url = url.strip().rstrip(".,;)")
    url = re.sub(r"^(?:https?://)?(?:dx\.)?(?:www\.)?", "", url, flags=re.I)
    return re.sub(r"^doi:\s*", "doi.org/", url, flags=re.I).rstrip("/").lower()


# How an entry plausibly opens: "Surname, First", "Corporate Name. (2019)" or a repeated-author dash.
_ENTRY_START = re.compile(r"^(?:(?:[^\W\d_][\w'\u2019-]*\s+){0,3}[^\W\d_][\w'\u2019-]*,\s+[^\W\d_]"
                          r"|[^.]{2,80}\.\s*\((?:1[5-9]|20)\d\d|(?:-{3}|\u2014{2,3}))")
_HAS_YEAR = re.compile(r"\b(?:1[5-9]|20)\d\d\b|\bn\.d\.")
_ENTRY_END = re.compile(r"[.)\]]$|https?://\S+$|doi:\s*\S+$")


def _ends_entry(sofar: str, following: str) -> bool:
    """True when *sofar* reads as a finished entry and *following* may begin another.

    An arXiv id also finishes one, unless the next line is plainly the rest of it.
    """
    if _ENTRY_END.search(sofar):
        return True
    refs_mod = importlib.import_module("concordance.references")
    arxiv_end = refs_mod._ARXIV.pattern + r"(?:\s*\[[^\]]*\])?$"
    if not re.search(arxiv_end, sofar, re.I):
        return False
    # a line of only links, or of access details, still belongs to the entry above
    if following and (re.match(r"(?:Available|Retrieved|Accessed)\b", following)
                      or not re.search(r"\w", refs_mod._LINK.sub("", following))):
        return False
    return not refs_mod._is_tail(following, sofar)


def _split_wrapped(lines: list) -> list:
    """One paragraph of unmarked, unindented lines as a list of entries' lines."""
    texts = [t for _, t in lines]
    if all(_HAS_YEAR.search(t) and _ends_entry(t, after) for t, after in zip(texts, texts[1:] + [""])):
        return [[line] for line in lines]                 # one entry on each line
    chunks: list = []
    for number, text in lines:
        if chunks:
            sofar = " ".join(t for _, t in chunks[-1])
            starts = text[:1].isupper() or text[:1] in "-\u2014"
            if not (starts and _ENTRY_START.match(text) and _HAS_YEAR.search(sofar)
                    and _ends_entry(sofar, text)):
                chunks[-1].append((number, text))
                continue
        chunks.append([(number, text)])
    return chunks


def _reference_entries(section: list[Para]) -> list[tuple]:
    """Split the reference section into (line, raw entry, list number, wrapped lines)."""
    lines = [(n, t, ind, i) for i, p in enumerate(section) for n, t, ind in p.lines]
    if any(t.lstrip().startswith("@") for _, t, _, _ in lines):
        entries, buf, depth, start = [], [], 0, 0
        for number, text, _, _ in lines:
            if not buf:
                start = number
            buf.append(text.strip())
            depth += text.count("{") - text.count("}")
            if depth <= 0:
                entries.append((start, "\n".join(buf), None, None))
                buf, depth = [], 0
        if buf:
            entries.append((start, "\n".join(buf), None, None))
        return entries
    entries: list[tuple] = []
    auto = 0
    for para in section:
        rows = [(n, t.strip(), ind) for n, t, ind in para.lines if t.strip()]
        if not rows:
            continue
        marked = any(_LIST_MARK.match(t) for _, t, _ in rows)
        if not marked and len(rows) > 1 and not any(ind for _, _, ind in rows[1:]):
            for chunk in _split_wrapped([(n, t) for n, t, _ in rows]):
                entries.append((chunk[0][0], " ".join(t for _, t in chunk), None,
                                (chunk[0][0], chunk[-1][0]) if len(chunk) > 1 else None))
            continue
        current: list = []
        for number, text, indented in rows:
            mark = _LIST_MARK.match(text)
            listed = mark and (mark[1] or mark[2])
            if current and not mark and (marked or indented):
                current[1] += " " + text
                continue
            if current:
                entries.append((*current, None))
            current = [number, text[mark.end():] if mark else text, int(listed) if listed else None]
            if para.listed:
                auto += 1
                current[2] = auto
        if current:
            entries.append((*current, None))
    return [e for e in entries if e[1]]


def _parse_entry(raw: str):
    refs_mod = importlib.import_module("concordance.references")
    try:
        found, unparsed = refs_mod.parse_references(raw)
    except Exception as exc:  # a parser crash is an unread entry, never a pass
        return None, str(exc)
    if len(found) != 1 or unparsed:
        return None, "it did not read as exactly one reference"
    return found[0], None


def _reference_record(line: int, raw: str, number, parsed) -> dict:
    authors = [a for a in (getattr(parsed, "authors", None) or []) if a]
    if not authors:
        head = re.split(r"[.(\"\u201c]", raw, maxsplit=1)[0].strip(" ,")
        authors = [head] if head else []
    year = str(getattr(parsed, "year", "") or "")[:4]
    suffix = re.search(rf"\b{year}([a-z])\b", raw) if year else None
    key = re.match(r"\s*@\w+\s*\{\s*([^,\s]+)", raw)
    return {"id": _short_id("R", " ".join(raw.split())), "line": line, "raw": raw, "number": number,
            "title": (getattr(parsed, "title", "") or "").strip(), "authors": authors,
            "year": year, "suffix": suffix[1] if suffix else "",
            "venue": getattr(parsed, "venue", "") or "",
            "url": getattr(parsed, "url", None), "doi": getattr(parsed, "doi", None),
            "arxiv": getattr(parsed, "arxiv_id", None),
            "key": key[1] if key else None, "cited": False}


class _Refs:
    def __init__(self, records: list[dict]):
        self.records = records

    def surnames(self) -> set[str]:
        return {plain(_surname(r["authors"][0])) for r in self.records if r["authors"]}

    def match(self, names, year="", etal=False) -> list[dict]:
        year, suffix = year[:4], year[4:]
        if year:                        # a surname and the year in the entry as written; no parsing needed
            want = [rf"(?<!\w){re.escape(plain(_surname(n)))}(?!\w)" for n in names]
            when = rf"(?<!\d){year}{suffix}" + ("" if suffix else r"(?!\d)")
            return [r for r in self.records
                    if all(re.search(w, plain(r["raw"])) for w in want) and re.search(when, plain(r["raw"]))]
        out = []
        for ref in self.records:
            if not ref["authors"]:
                continue
            people = [{plain(a), plain(_surname(a))} for a in ref["authors"]]
            wanted = [plain(n) for n in names]
            if wanted[0] not in people[0]:
                continue
            if not all(any(n in p for p in people) for n in wanted[1:]):
                continue
            if etal and len(people) < 2 and "et al" not in ref["raw"] and " others" not in ref["raw"]:
                continue
            out.append(ref)
        return out

    def by_title(self, title: str) -> list[dict]:
        want = plain(title).strip(" .,;:")
        if len(want) < 4:
            return []
        return [r for r in self.records if plain(r["title"]).startswith(want)]

    def by_url(self, url: str) -> list[dict]:
        want = _norm_url(url)
        out = []
        for r in self.records:
            urls = [r["url"], "doi.org/" + r["doi"] if r["doi"] else None]
            urls += re.findall(r"(?:https?://|www\.)[^\s<>\"{}]+", r["raw"])
            if any(u and _norm_url(u) == want for u in urls):
                out.append(r)
        return out

    def by_identifier(self, found: str) -> list[dict]:
        arxiv = re.match(r"(?i)arxiv\s*:\s*([\w./-]+?)(?:v\d+)?$", found)
        if arxiv:
            return [r for r in self.records if r["arxiv"] == arxiv[1]]
        number = re.match(r"(?i)PMC?ID:?\s*(\d+)", found)
        if number:
            return [r for r in self.records if re.search(rf"(?<!\d){number[1]}(?!\d)", r["raw"])]
        doi = re.match(r"(?i)(?:doi:?\s*)?(10\..+)$", found)
        return self.by_url("doi.org/" + doi[1] if doi else found)

    def by_number(self, n: int) -> list[dict]:
        marked = [r for r in self.records if r["number"] is not None]
        if marked:
            return [r for r in marked if r["number"] == n]
        return [self.records[n - 1]] if 0 < n <= len(self.records) else []

    def by_key(self, key: str) -> list[dict]:
        exact = [r for r in self.records if r["key"] == key]
        if exact:
            return exact
        m = re.match(r"^([^\W\d_][\w'-]*?)[_:-]?((?:1[5-9]|20)\d\d)([a-z]?)", key)
        return self.match([m[1]], m[2] + m[3]) if m else []


# ---- sentences and quotations ----------------------------------------------

_ABBREVIATIONS = {"p", "pp", "al", "vol", "no", "ed", "eds", "trans", "cf", "e.g", "i.e", "ibid", "dr",
                  "mr", "mrs", "ms", "prof", "st", "fig", "ca", "c", "viz", "vs", "ch", "chap", "rev",
                  "fr", "sr", "jr", "n.d", "esp", "approx", "d", "b", "r"}
_TRAILING = r"(?:\[\^[^\]]+\]|\[[\d,\s\u2013-]+\]|[\u00b9\u00b2\u00b3\u2070\u2074-\u2079]+)*"


# A citation mark written apart, after the end of a sentence: [1], [^1], [@key], raised numbers,
# (Smith, 2020), (Nadar), (12), Ibid. and \cite{...}.
_MARK = (r"(?:\[[^\[\]]*(?:\d|[@^])[^\[\]]*\]|[\u00b9\u00b2\u00b3\u2070\u2074-\u2079]+"
         r"|\((?:[^().!?]|\b(?:pp?|al|ibid|n\.d|ch|refs?|cf|e\.g)\.)*(?:\d|[Ii]bid|n\.d)(?:[^().!?]|\b(?:pp?|al|ibid|n\.d|ch)\.)*\)"
         r"|\([A-Z][\w'\u2019-]+(?:,? (?:op|loc)\. cit\.)?\)|[Ii]bid\.|\\\w*[Cc]ite\w*(?:\[[^\]]*\])*\{[^}]*\})")
_MARKS = re.compile(rf"(?:\s+{_MARK}(?:\s*[,;]?\s*{_MARK})*[.,;]?)+(?=\s|$)")
# "[1] shows that ..." opens its own sentence.
_OPENS = re.compile(r"(?:argues|argued|writes|wrote|shows|showed|claims|claimed|contends|notes|noted|says|said|"
                    r"observes|observed|finds|found|suggests|suggested|demonstrates|demonstrated|concludes|"
                    r"concluded|holds|explains|explained|proposes|proposed|describes|described)\s+(?:that|how|a|an|the)\b")


def sentences(text: str, quotes: list, links: list = ()) -> list[tuple[int, int]]:
    out, start = [], 0
    for m in re.finditer(r"[.!?\u2026][\"'\u201d\u2019)\]\u00bb]*" + _TRAILING + r"(?=\s+(\S))", text):
        follow, end = m[1], m.end()
        if end < start:
            continue
        marks = _MARKS.match(text, end)
        # A link written there may be the source of what went before: show both as one.
        if any(at == len(text) - len(text[end:].lstrip(" ([")) for _, _, at in links):
            continue
        if marks:
            rest = text[marks.end():].lstrip()
            if not _OPENS.match(rest):
                # The marks cite what they follow. Before a lower-case word the text cannot tell
                # where the next sentence starts, so the reviewers are shown both as one.
                if rest[:1].islower():
                    continue
                end = marks.end()
        if end == m.end() and not (follow.isupper() or follow in "\"'\u201c\u2018([\u00ab"):
            continue
        if any(q[0] < m.start() and m.end() < q[1] for q in quotes):
            continue
        if text[m.start()] == ".":
            word = re.search(r"([\w.]*)$", text[:m.start()])[1].lower()
            if word in _ABBREVIATIONS or (len(word) == 1 and word.isalpha()):
                continue
        before = text[start:m.start()]
        if before.count("(") > before.count(")") and ")" not in m[0]:
            continue
        out.append((start, end))
        start = end
        while start < len(text) and text[start] == " ":
            start += 1
    if start < len(text):
        out.append((start, len(text)))
    # "... concede.” (Smith 2020)": a lone citation belongs to the sentence before it.
    merged = out[:1]
    for a, b in out[1:]:
        if re.fullmatch(r"\([^()]*\)[.,;]?|\[[^\[\]]*\][.,;]?", text[a:b].strip()):
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    return merged


_PAIRED = {"\u201c": "\u201d", "\u00ab": "\u00bb", '"': '"', "\u201e": "\u201c", "\u2039": "\u203a",
           "\u300c": "\u300d", "\u300e": "\u300f", "\uff02": "\uff02", "\u2033": "\u2033"}


def quote_spans(text: str) -> tuple[list[tuple[int, int, str]], list[str]]:
    """(start, end, words inside) for each quotation, and what could not be paired."""
    spans, trouble = [], []
    opened, closer, depth = None, "", 0
    for i, c in enumerate(text):
        if opened is None:
            if c == '"' and i and text[i - 1].isdigit():
                continue
            if c == "\u2033" and i and text[i - 1].isdigit():
                continue
            if c in _PAIRED:
                opened, closer, depth = i, _PAIRED[c], 1
            elif c == "\u201d":
                trouble.append("a closing quotation mark has no opening mark")
        elif c == closer or (text[opened] == "\u201e" and c == "\u201d"):
            depth -= 1
            if not depth:
                spans.append((opened, i + 1, text[opened + 1:i].strip()))
                opened = None
        elif c == text[opened] and c != closer:
            depth += 1
    if opened is not None:
        trouble.append("a quotation mark is opened and never closed")
    for m in re.finditer(r"(?:^|(?<=[\s(\[\u2014\u2013-]))([\u2018'])(?=[^\s\d])", text):
        if any(a <= m.start() < b for a, b, _ in spans):
            continue
        close = "\u2019" if m[1] == "\u2018" else "'"
        ends = [e.start() for e in re.finditer(rf"(?<=[^\s]){close}(?![^\W_])", text)
                if e.start() > m.start()]
        # A plural possessive (workers' strikes) is not the end while a better end exists.
        better = [e for e in ends if not (text[e - 1] == "s" and re.match(r"\s+[a-z]", text[e + 1:]))]
        end = (better or ends or [None])[0]
        if end is None:
            if m[1] == "\u2018":
                trouble.append("a single quotation mark is opened and never closed")
            continue
        spans.append((m.start(), end + 1, text[m.end():end].strip()))
    return sorted(s for s in spans if s[2]), trouble


# ---- citations -------------------------------------------------------------

_YEAR = r"(?:(?:1[5-9]|20)\d\d[a-z]?|n\.d\.|forthcoming|in press)"
_LOC = r"(?:(?:pp?|ch|chap|sec|para)\.?\s*)?[\divxlc]+(?:\s*[-\u2013]\s*\d+)?(?:\s*(?:f|ff)\.?)?"
_DIGITS = "\u2070\u00b9\u00b2\u00b3\u2074\u2075\u2076\u2077\u2078\u2079"
_RAISED = re.compile(f"[{_DIGITS}]+(?:\\s*[,\\-\\u2013\\u207b]\\s*[{_DIGITS}]+)*")
_EXTRA = r"(?:\s*[,;:]\s*(?:pp?|figs?|ch|chap|sec|eq|table|para)\b\.?[^\[\]]*)?"
_NUMBERS = r"(\d{1,3}[a-z]?(?:\s*[-\u2013\u2014,;]\s*\d{1,3}[a-z]?)*)"
_IDENTIFIER = re.compile(
    r"(?i)(?:https?://|www\.|doi\.org/)[^\s<>\"\u201d)\]]+|\bdoi:?\s*10\.\d{4,9}/[^\s<>\")\]]+"
    r"|\barxiv\s*:\s*[\w./-]+|\bPMC?ID:?\s*\d+|(?<![\w/.])10\.\d{4,9}/[^\s<>\")\]]+")
# Words that a date in brackets may carry without naming anyone.
_DATE_WORDS = set("""in on at the a an of since until from by around about circa born died est founded
established revised reprinted late early mid from""".split())
_PREFIX = re.compile(r"^(?:(?:see also|see|cf\.|e\.g\.,?|i\.e\.,?|compare|qtd\. in|quoted in|as cited in|"
                     r"cited in|also|and)\s+)+", re.I)
_REPORTING = (r"(?:argues?|argued|writes?|wrote|shows?|showed|shown|claims?|claimed|contends?|contended|notes?|"
              r"noted|says?|said|observes?|observed|maintains?|maintained|finds?|found|suggests?|"
              r"suggested|demonstrates?|demonstrated|concludes?|concluded|reports?|reported|holds?|"
              r"insists?|insisted|explains?|explained)")


def _parentheses(text: str):
    depth, start = 0, 0
    for i, c in enumerate(text):
        if c == "(":
            if not depth:
                start = i
            depth += 1
        elif c == ")" and depth:
            depth -= 1
            if not depth:
                yield start, i + 1, text[start + 1:i].strip()


def _names_before(text: str, end: int):
    """The author names a narrative citation "Smith and Jones (2020)" leans on."""
    words = text[:end].rstrip().split(" ")
    taken = []
    for word in reversed(words):
        bare = word.strip(",")
        core = re.sub(r"['\u2019]s?$", "", bare)
        if bare in ("and", "&", "et", "al.", "al.'s") or bare.lower() in _PARTICLES | {"of"} \
                or (_is_name(core) and not core.endswith((".", ":", ";"))):
            taken.insert(0, word)
            continue
        break
    return " ".join(taken)


def _phrase_not_a_name(text: str, start: int, end: int, words: list) -> str:
    """"Paris Commune (1871)": a thing with a date, when nothing says it is a source.

    A single name, a pair joined by "and", "et al.", a reporting verb after the
    brackets or a lead-in such as "according to" all keep it a citation.
    """
    phrase = list(words)
    while phrase and phrase[0].lower() in ("the", "a", "an", "in", "at", "after", "before", "during",
                                           "since", "as", "but", "and", "by", "see"):
        phrase = phrase[1:]
    if not phrase or any(w in ("and", "&") or w.startswith("al.") or w.endswith(("'s", "\u2019s"))
                         for w in phrase):
        return ""
    if plain(phrase[-1]) in _NOT_AUTHORS:
        return " ".join(phrase)
    if len(phrase) < 2:
        return ""
    before = text[:text.rfind(" ".join(words), 0, start)]
    if re.search(rf"^\s*,?\s*(?:also\s+|has\s+|have\s+)?{_REPORTING}\b", text[end:]) or \
            re.search(r"(?i)(according to|see|by|work of|study of|cf\.)\s*$", before):
        return ""
    return " ".join(phrase)


_NAME_YEAR = re.compile(r"([^\W\d_][\w'\u2019-]+)(?:\s+et al\.?)?(?:['\u2019]s)?[\s,(]{1,3}(?:1[5-9]|20)\d\d[a-z]?\b")


def _unmistakable(label: str) -> bool:
    """A name with a year. Anything else with no entry is for the reviewers to judge."""
    if "fits more than one entry" in label:
        return False
    text = _IDENTIFIER.sub(" ", label)
    return any(plain(m[1]) not in _NOT_AUTHORS | _DATE_WORDS | {"accessed", "retrieved"}
               for m in _NAME_YEAR.finditer(text))


def _looks_cited(part: str) -> bool:
    """A capitalised name together with a year at the end, or with a promise of one."""
    if not re.search(rf"(?:{_YEAR}(?:\s*[,:]\s*{_LOC})?\s*$)|\bforthcoming\b|\bin press\b", part):
        return False
    return any(w[0].isupper() and plain(w) not in _NOT_AUTHORS
               for w in re.findall(r"[^\W\d_][\w'\u2019-]+", part))


class _Finder:
    """Citations in one paragraph."""

    def __init__(self, refs: _Refs, numbered_list: bool):
        self.refs = refs
        self.numbered_list = numbered_list
        self.last: list = []          # references of the latest citation, for ibid
        self.notes: dict = {}         # footnote id -> (references, missing)
        self.line = 0
        self.skipped: list = []       # read as not a citation, so a person can look

    def skip(self, words: str, why: str):
        entry = {"line": self.line, "text": words, "why": why}
        if entry not in self.skipped:
            self.skipped.append(entry)

    def find(self, text: str, quotes: list, links: list, spans: list, trouble: list) -> list[dict]:
        found: list[dict] = []
        passed: list = []                 # held citations; no later rule may read them another way

        def quoted(at):
            return any(a <= at < b for a, b, _ in quotes)

        def add(start, end, style, refs=(), missing=()):
            if quoted(start) or any(start < c["end"] and c["start"] < end for c in found) \
                    or any(start < b and a < end for a, b in passed):
                return
            refs = list(dict.fromkeys(r["id"] for r in refs))
            # A bracketed number in a paper with a numbered list is unmistakable too.
            sure = [m for m in missing if style == "numbered" and self.numbered_list or _unmistakable(m)]
            if sure != list(missing):
                self.skip(text[start:end], "reads like a citation and has no one entry")
                if not refs and not sure:
                    passed.append((start, end))
                    return
            missing = sure
            found.append({"start": start, "end": end, "text": text[start:end], "style": style,
                          "reference_ids": refs, "missing": list(missing)})
            if refs:
                self.last = [r for r in self.refs.records if r["id"] in refs]

        def sentence_of(at):
            return next(((a, b) for a, b in spans if a <= at < b), (0, len(text)))

        after: dict = {}
        for label, url, at in links:
            if at < 0 or text[at:at + len(label)] != label:
                at = text.find(label, after.get(label, 0))
            after[label] = at + len(label)
            if at < 0 or not re.match(r"(?i)(https?://|doi:|www\.)", url):
                continue
            hit = self.refs.by_url(url)
            add(at, at + len(label), "link", hit, [] if hit else [url])
        for m in re.finditer(r"\[(?=[^\]]*@)([^\]]*)\]|\\\w*[Cc]ite\w*\*?(?:\[[^\]]*\])*\{([^}]*)\}", text):
            keys = re.findall(r"@([\w:.#$%&+?<>~/-]*\w)", m[1]) if m[1] is not None \
                else [k.strip() for k in m[2].split(",")]
            if keys:
                hits = [(k, self.refs.by_key(k)) for k in keys]
                add(m.start(), m.end(), "key", [h[0] for _, h in hits if len(h) == 1],
                    [k for k, h in hits if len(h) != 1])
        for m in re.finditer(r"(?<![\w.@\[/])@([A-Za-z][\w:-]*(?:19|20)\d\d[a-z]?)", text):
            hit = self.refs.by_key(m[1])
            add(m.start(), m.end(), "key", hit if len(hit) == 1 else [], [] if len(hit) == 1 else [m[1]])
        def numbered(m, listed, mark):
            numbers, hits = self._numbers(listed)
            # "[0, 1]" and "the range [1, 100]" are intervals. They are held, not read.
            if len(re.findall(r"\d+", listed)) > 1:
                before = text[:m.start()]
                if 0 in numbers or before.count("$") % 2 or \
                        re.search(r"(?i)(?:\b(?:range|interval|between)\s+(?:of\s+)?|[=\u2208<>\u2264\u2265]\s*|\\in\s+)$", before):
                    return
            add(m.start(), m.end(), "numbered", [h[0] for _, h in hits if len(h) == 1],
                [mark.format(n) for n, h in hits if len(h) != 1] or ([m[0]] if not numbers else []))

        brackets = []
        for m in re.finditer(r"(?i)\[(?:refs?\.?\s*)?" + _NUMBERS + _EXTRA + r"\]", text):
            numbered(m, m[1], "[{}]")
            brackets.append((m.start(), m.end(), m[1]))
        for (_, a, first), (b, end, second) in zip(brackets, brackets[1:]):
            if re.fullmatch(r"\s*[-\u2013\u2014]\s*", text[a:b]):      # [1]-[3] takes in [2]
                low, high = int(re.findall(r"\d+", first)[-1]), int(re.findall(r"\d+", second)[0])
                later = next((c for c in found if c["start"] == b), None)
                for n in range(low + 1, min(high, low + 200)) if later else ():
                    hit = self.refs.by_number(n)
                    later["reference_ids"] += [hit[0]["id"]] if len(hit) == 1 else []
                    later["missing"] += [] if len(hit) == 1 else [f"[{n}]"]
        for m in re.finditer(r"(?i)\(refs?\.?\s*" + _NUMBERS + _EXTRA + r"\)", text):
            numbered(m, m[1], "({})")
        for m in _RAISED.finditer(text):
            before = re.search(r"([^\W_]*)$", text[:m.start()])[1]
            # m\u00b2, x\u00b3 and 10\u2075 are powers; they are held, not read.
            if before == "10" or (m[0] in ("\u00b2", "\u00b3") and (len(before) == 1 or before in ("cm", "km", "mm", "ft"))):
                continue
            listed = m[0].translate(_SUP_BACK).replace("\u207b", "-")
            numbers = self._numbers(listed)[0]
            if not self.numbered_list and len(numbers) == 1 and str(numbers[0]) in self.notes:
                got, missing = self.notes[str(numbers[0])]
                if got or missing:
                    add(m.start(), m.end(), "superscript", got, missing)
                    if found and found[-1]["start"] == m.start():
                        found[-1]["footnote"] = str(numbers[0])
                continue
            hits = [self.refs.by_number(n) for n in numbers] if self.numbered_list else [[]]
            good = hits and all(len(h) == 1 for h in hits)
            add(m.start(), m.end(), "superscript", [h[0] for h in hits if len(h) == 1], [] if good else [m[0]])

        if self.numbered_list:
            listing = re.findall(r"\((\d)\)\s+[a-z]", text)          # "(1) wages, (2) hours"
            for m in re.finditer(r"\(" + _NUMBERS + r"(?:,\s*pp?\.\s*[\d\u2013-]+)?\)", text):
                numbers, hits = self._numbers(m[1])
                if listing[:2] == ["1", "2"] and re.match(r"\s+[a-z]", text[m.end():]):
                    continue
                if not all(len(h) == 1 for _, h in hits):
                    continue                                # held for the readers
                add(m.start(), m.end(), "numbered", [h[0] for _, h in hits], [])

        for start, end, content in _parentheses(text):
            if quoted(start):
                continue
            self._parenthesis(text, start, end, content, sentence_of(start), found, quotes, add, trouble)

        # Anything else in square brackets that names someone and a year is a citation
        # in a shape this reader does not know.
        for m in re.finditer(r"\[([^\[\]]*)\]", text):
            if _looks_cited(m[1]) and not re.search("[\"\u201c]", m[1]) and not quoted(m.start()) \
                    and not any(m.start() < c["end"] and c["start"] < m.end() for c in found):
                trouble.append(f"could not read the citation [{m[1]}]")
        for m in re.finditer(r"(?<!\w)(?i:ibid)\b\.?", text):
            if not quoted(m.start()) and not any(c["start"] <= m.start() < c["end"] for c in found):
                add(m.start(), m.end(), "ibid", self.last, [] if self.last else ["Ibid. with nothing before it"])

        surnames = self.refs.surnames()
        for m in re.finditer(rf"([^\W\d_][\w'\u2019-]+)(?:\s+et al\.)?\s+(?:also\s+|has\s+|have\s+)?{_REPORTING}\b", text):
            a, b = sentence_of(m.start())
            if plain(m[1]) in surnames and not any(a <= c["start"] < b for c in found):
                hit = self.refs.match([m[1]])
                add(m.start(1), m.end(1), "narrative", hit if len(hit) == 1 else [],
                    [] if len(hit) == 1 else [f"{m[1]} (more than one entry: add the year)"])
        for a, b in spans:
            years = [y for y in re.finditer(r"(?<![\w.,-])(?:1[5-9]|20)\d\d(?![\w]|[.,]\d)", text)
                     if a <= y.start() < b and not quoted(y.start())
                     and not any(c["start"] <= y.start() < c["end"] for c in found)]
            if not years:
                continue
            listed = {r for c in found if a <= c["start"] < b for r in c["reference_ids"]}
            for ref in self.refs.records:
                if ref["id"] in listed or not ref["authors"] or ref["year"] not in {y[0] for y in years}:
                    continue
                name = plain(_surname(ref["authors"][0]))
                for word in re.finditer(r"[^\W\d_][\w\u2019'-]*", text[a:b]):
                    if plain(re.sub(r"['\u2019]s$", "", word[0])) == name and word[0][0].isupper() \
                            and not quoted(a + word.start()):
                        add(a + word.start(), a + word.end(), "narrative", [ref])
                        break
        for m in _IDENTIFIER.finditer(text):
            url = m[0].rstrip(".,;:")
            hit = self.refs.by_identifier(url)
            add(m.start(), m.start() + len(url), "link", hit, [] if hit else [url])
        return sorted(found, key=lambda c: c["start"])

    def _numbers(self, listed: str):
        numbers = []
        for part in re.split(r"[,;]", listed):
            letter = re.search(r"\d+[a-z]", part)
            if letter:                              # "[12a]" names no numbered entry
                numbers.append(letter[0])
                continue
            bounds = [int(x) for x in re.findall(r"\d+", part)]
            numbers += range(bounds[0], min(bounds[-1], bounds[0] + 200) + 1) if len(bounds) == 2 else bounds
        return numbers, [(n, [] if isinstance(n, str) else self.refs.by_number(n)) for n in numbers]

    def _parenthesis(self, text, start, end, content, sentence, found, quotes, add, trouble):
        surnames = self.refs.surnames()
        earlier = [c for c in found if sentence[0] <= c["start"] < start]
        refs, missing, names, etal, style = [], [], None, False, "author-year"
        narrative_start = None

        def resolve(who, year, et, label):
            nonlocal refs, missing
            hit = self.refs.match(who, "" if year == "n.d." else year, et)
            if len(hit) == 1:
                refs += hit
            else:
                missing.append(label if not hit else f"{label} (fits more than one entry)")

        def not_author(who):
            return plain(who[0]).split()[-1] in _NOT_AUTHORS and plain(_surname(who[0])) not in surnames

        def scripture(part):
            book = _PASSAGE.match(part)
            if book and book[2].lower().replace("\u2019", "'") in _SCRIPTURE and plain(book[2]) not in surnames:
                return "passage" if _scripture(part) else "impossible"
            return ""

        for part in (p.strip() for p in content.split(";")):
            part = _PREFIX.sub("", part).strip()
            if not part:
                continue
            kind = scripture(part)
            if kind == "passage":
                self.skip(f"({part})", "a scripture passage")
                continue
            if kind == "impossible":       # no such chapter or verse, so it names something else
                missing.append(part)
                continue
            title = re.match(rf"^[\"\u201c]([^\"\u201d]+)[\"\u201d]\s*(?:{_LOC})?$", part)
            author_year = re.match(rf"^(.*?[^\d\s,]),?\s+({_YEAR}(?:\s*,\s*{_YEAR})*)(?:\s*[,:]\s*(.*))?$", part)
            year_only = re.match(rf"^({_YEAR}(?:\s*,\s*{_YEAR})*)(?:\s*[,:]\s*{_LOC})?$", part)
            author_page = re.match(rf"^(.*?[^\d\s,]),?\s+(?:pp?\.\s*)?\d{{1,4}}(?:\s*[-\u2013]\s*\d+)?$", part)
            if re.match(r"(?i)^ibid\b", part):
                if self.last:
                    refs += self.last
                else:
                    missing.append("Ibid. with nothing before it")
            elif title:
                hit = self.refs.by_title(title[1])
                if len(hit) == 1:
                    refs += hit
                    style = "title"
                elif re.search(r"\d", part):
                    missing.append(title[1])
            elif year_only:
                years = re.findall(_YEAR, year_only[1])
                if names is None:
                    phrase = _names_before(text, start)
                    words = phrase.split(" ") if phrase else []
                    choice = None
                    for i in range(len(words)):
                        tail = split_names(" ".join(words[i:]))
                        if tail and self.refs.match(tail[0], "", tail[1]):
                            choice, words = tail, words[i:]
                            break
                    cued = bool(re.match(rf"\s*,?\s*(?:also\s+|has\s+|have\s+)?{_REPORTING}\b", text[end:])
                                or re.search(r"(?i)(according to|see|by|work of|study of|cf\.)\s*$",
                                             text[:text.rfind(phrase, 0, start)] if phrase else "")
                                or re.search(r"(?i)\bet al\b|forthcoming|in press", phrase + content))
                    if choice is None and words:
                        pair = 3 if len(words) >= 3 and words[-2] in ("and", "&") else 1
                        if words[-1].startswith("al."):
                            pair = 3
                        named_thing = _phrase_not_a_name(text, start, end, words)
                        if named_thing:
                            self.skip(f"{named_thing} {text[start:end]}",
                                      "a capitalised phrase that matches no reference entry")
                            words = []
                        else:
                            words = words[-pair:]
                        choice = split_names(" ".join(words)) if words else None
                        # "Hull (1893)": one capitalised word and a date, with nothing to say it is a source.
                        if choice and not cued and len(choice[0]) == 1 and not choice[1] \
                                and len(words) == 1 and not words[0].endswith(("'s", "\u2019s")) \
                                and not any(self.refs.match(choice[0], y) for y in years):
                            self.skip(f"{words[0]} {text[start:end]}", "a capitalised word and a date")
                            choice = None
                        if choice and not cued and not_author(choice[0]):
                            self.skip(f"{' '.join(words)} {text[start:end]}", "not a person's name")
                            choice = None
                    if choice:
                        names, etal = choice
                        phrase = " ".join(words)
                        narrative_start = text.rfind(phrase, 0, start)
                        style = "narrative"
                if not names and not earlier:
                    before = text[sentence[0]:start]
                    named = [w for w in re.findall(r"[^\W\d_][\w\u2019-]+(?:'[\w]+)?", before)
                             if plain(re.sub(r"['\u2019]s$", "", w)) in surnames]
                    if named:
                        names, style = [re.sub(r"['\u2019]s$", "", named[-1])], "narrative"
                    elif re.search(rf"\b{_REPORTING}\b", before):
                        self.skip(text[start:end], "could not tell whose work this cites")
                if names:
                    for year in years:
                        resolve(names, year, etal, f"{', '.join(names)} {year}")
            elif author_year and split_names(author_year[1]):
                who, et = split_names(author_year[1])
                if not not_author(who):
                    names, etal = who, et
                    for year in re.findall(_YEAR, author_year[2]):
                        resolve(who, year, et, f"{author_year[1]} {year}")
                else:
                    self.skip(f"({part})", "a date or a label, not an author")
            elif author_year and re.fullmatch(r"[^\W\d_]+(?:[ '\u2019-][^\W\d_]+){0,3}", author_year[1]) \
                    and not {w.lower() for w in re.findall(r"[^\W\d_]+", author_year[1])} & (_DATE_WORDS | _NOT_AUTHORS):
                missing.append(f"{author_year[1]} {author_year[2]}")          # (bell hooks, 1981)
            elif (bare := re.fullmatch(r"([^\W\d_][\w'\u2019-]+)(,?\s*(?:op|loc)\.\s*cit\.?.*)?", part)) \
                    and plain(bare[1]) in surnames:
                resolve([bare[1]], "", False, bare[1])                           # (Nadar), (Nadar, op. cit.)
                style = "author-page"
            elif author_page and split_names(author_page[1]):
                who, et = split_names(author_page[1])
                if not not_author(who):
                    style = "author-page"
                    resolve(who, "", et, author_page[1])
                else:
                    self.skip(f"({part})", "a date or a label, not an author")
            elif re.match(rf"^{_LOC}$", part):
                if earlier or refs or missing:
                    continue                      # a page for a citation already listed
                after_quote = any(sentence[0] <= a and b <= start for a, b, _ in quotes)
                named = [w for w in re.findall(r"[^\W\d_][\w'\u2019-]+", text[sentence[0]:start])
                         if plain(w) in surnames]
                if named:
                    resolve([named[-1]], "", False, named[-1])
                    style = "narrative"
                elif after_quote or re.match(r"(?i)^pp?\.", part):
                    if self.last:
                        refs += self.last
                        style = "page"
                    else:
                        missing.append(f"({part}) with no author")
            else:
                listed = any(re.search(rf"(?<!\w){re.escape(s)}(?!\w)", plain(part)) for s in surnames)
                if re.search(r"\bet al\b|\bpp?\.\s*\d", part) or _looks_cited(part) or \
                        (listed and re.search(r"\d|forthcoming|in press", part)):
                    # A name with a year at its end is a citation in a shape this reader does not
                    # know, and no reviewer can clear that. A quoted word may be a tool or a title.
                    if _looks_cited(part) and not re.search("[\"\u201c]", part):
                        trouble.append(f"could not read the citation ({content})")
                    else:
                        self.skip(text[start:end], "could not read this as a citation")
        if refs or missing:
            begin = narrative_start if narrative_start is not None and narrative_start >= 0 else start
            add(begin, end, style, refs, missing)


def _footnote_citations(text: str, links: list, finder: _Finder, previous: list):
    """(references, missing) named by one footnote; both empty for plain commentary."""
    refs, missing = [], []
    quotes, _ = quote_spans(text)
    spans = sentences(text, quotes, links)
    # "(Leeds: Press, 2020)" after a listed title is publication detail, not a citation.
    for ref in finder.refs.records:
        short = " ".join(ref["title"].split()[:3])
        if short:
            text = re.sub(rf"(?i)({re.escape(short)}[^;()]*?)\s*\([^()]*(?:1[5-9]|20)\d\d\)", lambda m: f"{m[1]}, {ref['year']}", text)
    inline = finder.find(text, quotes, links, spans, [])
    for cite in inline:
        refs += [r for r in finder.refs.records if r["id"] in cite["reference_ids"]]
        missing += cite["missing"]
    for part in (p.strip() for p in re.split(r";\s+", text)):
        if not part or any(c["text"] in part for c in inline):
            continue
        part = _PREFIX.sub("", part)
        if re.match(r"(?i)^ibid\b", part):
            if previous or refs:
                refs += previous or refs[-1:]
            else:
                missing.append("Ibid. with nothing before it")
            continue
        flat = plain(part)
        hits = []
        for ref in finder.refs.records:
            if not ref["authors"]:
                continue
            author = re.search(rf"(?<!\w){re.escape(plain(_surname(ref['authors'][0])))}(?!\w)", flat)
            if not author:
                continue
            short = " ".join(plain(ref["title"]).split()[:3])
            years = re.findall(r"\b(?:1[5-9]|20)\d\d\b", part)
            if (ref["year"] and ref["year"] in years) or (short and short in flat) or \
                    (not years and re.search(r",\s*(?:pp?\.\s*)?\d+", part)):
                hits.append(ref)
        if len(hits) == 1:
            refs += hits
            continue
        looks_like = re.match(r"^([^\W\d_][\w'\u2019.-]*)(?:\s+[^\W\d_][\w'\u2019.-]*){0,4}?(?:,|\s+\(?\d)", part)
        evidence = re.search(rf"\b(?:1[5-9]|20)\d\d\b|\bpp?\.\s*\d|https?://|,\s*\d+\.?$", part)
        if hits:
            missing.append(f"{part} (fits more than one entry)")
        elif re.match(r"^(?:[A-Z][\w'\u2019.-]*\s+){1,3}[A-Z][\w'\u2019-]+,\s+[\"\u201c]?[A-Z]", part) \
                or re.search(r"\bop\. cit\.", part) \
                or (looks_like and evidence and looks_like[1][0].isupper() and plain(looks_like[1]) not in _NOT_AUTHORS):
            missing.append(part)
    return refs, missing


# ---- the inventory ----------------------------------------------------------

_OPENERS = {"\u201c": "\u201d", '"': '"'}


def _unclosed(text: str) -> str:
    """The mark that opens a quotation here and never closes, if any."""
    spans, trouble = quote_spans(text)
    if not any("never closed" in t for t in trouble):
        return ""
    for i in range(len(text) - 1, -1, -1):
        if text[i] in _OPENERS and not any(a <= i < b for a, b, _ in spans):
            return text[i]
    return ""


def _chains(body: list[Para]) -> list[list[Para]]:
    """Runs of paragraphs that carry one quotation on.

    Printed convention: each paragraph opens with a quotation mark and only the
    last one closes. The missing marks are supplied so each part reads as its
    own quotation. Block quotations that follow each other are one run too.
    """
    chains, i = [], 0
    paras = [p for p in body if p.kind != "footnote"]
    while i < len(paras):
        first = paras[i]
        chain = [first]
        mark = _unclosed(first.text) if first.kind != "heading" else ""
        if mark:
            for para in paras[i + 1:]:
                if not para.text.startswith(mark):
                    break
                chain.append(para)
                if _unclosed(para.text) != mark:
                    break
            if len(chain) > 1 and _OPENERS[mark] in chain[-1].text[1:] and not _unclosed(chain[-1].text):
                for para in chain[:-1]:
                    number, words, indented = para.lines[-1]
                    para.lines[-1] = (number, words + _OPENERS[mark], indented)
            else:
                chain = [first]
        elif first.kind == "quote":
            while i + len(chain) < len(paras) and paras[i + len(chain)].kind == "quote":
                chain.append(paras[i + len(chain)])
        if len(chain) > 1:
            chains.append(chain)
        i += len(chain)
    return chains


def _words(text: str) -> int:
    return len(re.findall(r"[^\W_]+(?:['\u2019-][^\W_]+)*", text))


def build(path) -> dict:
    path = Path(path)
    paras = read_paper(path)
    problems, warnings = [], []

    def problem(kind, line, what, fix, **extra):
        problems.append({"kind": kind, "line": line, "what": what, "fix": fix, **extra})

    body, section, headings, inside = [], [], [], 0
    for para in paras:
        if para.kind == "heading":
            if _REF_HEADING.match(para.text.strip("*_ ")):
                inside = para.level or 1
                headings.append(para)
                continue
            if inside and (para.level <= inside or path.suffix.lower() == ".txt"):
                inside = 0
        elif inside and path.suffix.lower() == ".txt" and re.match(r"^(Appendix|Notes)\b.{0,40}$", para.text):
            inside = 0
        (section if inside and para.kind not in ("footnote", "header") else body).append(para)

    records, tangled = [], []
    spare_also: list = []
    for line, raw, number, wrapped in _reference_entries(section):
        parsed, why = _parse_entry(raw)
        if wrapped and (parsed is None or len(re.findall(r"\b(?:1[5-9]|20)\d\d[a-z]?\)?\.", raw)) > 1):
            tangled.append(wrapped)
            continue
        if parsed is None:
            problem("unread_entry", line, f"could not read this reference entry ({why}): {raw}",
                    "rewrite the entry in a standard style, or cut it")
        else:
            records.append(_reference_record(line, raw, number, parsed))

    if tangled:
        where = ", ".join(f"lines {a} to {b}" for a, b in tangled)
        problem("unread_list", tangled[0][0],
                f"could not tell where one reference entry ends and the next begins in {where}",
                "put a blank line between entries")

    for para in section:
        if not (para.also or para.pictures):
            continue
        record = next((r for r in records if r["raw"] in para.text or para.text in r["raw"]), None)
        if record:
            record.setdefault("also", []).extend(para.also)
        else:
            spare_also += para.also
        spare_also += [f"picture: {x}" for x in para.pictures]
        if record:
            spare_also += [a for a in para.also if a.startswith("link: ")]
    if path.suffix.lower() not in (".md", ".txt"):     # the reference headings are not paragraphs of their own
        for para in headings:
            spare_also += [f"heading: {para.text}", *para.also]
    footnotes: dict[str, list[Para]] = {}
    for para in body:
        if para.kind == "footnote":
            footnotes.setdefault(para.fid, []).append(para)
    if not section:                      # full notes with no list: the notes are the entries
        for notes in footnotes.values():
            for para in notes:
                for part in re.split(r";\s+", para.text):
                    parsed, _ = _parse_entry(part)
                    if parsed is not None and parsed.title and parsed.year:
                        records.append(_reference_record(para.line, part, None, parsed))
    unique = {}
    for record in records:
        unique.setdefault(record["id"], record)
    records = list(unique.values())
    for number, para in enumerate((p for p in body if p.text), 1):
        para.number = number
    if spare_also:
        holder = next((p for p in body if p.text), None)
        if holder:
            holder.also = holder.also + list(dict.fromkeys(spare_also))

    raws = _raw_texts(path, [p for p in body if p.text], records)
    refs = _Refs(records)
    numbered = any(r["number"] is not None for r in records)
    finder = _Finder(refs, numbered)

    note_refs, unsure, previous = {}, {}, []
    for fid, notes in footnotes.items():
        found, missing = [], []
        for para in notes:
            finder.line = para.line
            a, b = _footnote_citations(para.text, para.links, finder, previous)
            found += a
            missing += b
        unsure[fid] = [m for m in missing if not _unmistakable(m)]
        note_refs[fid] = (list({r["id"]: r for r in found}.values()), [m for m in missing if m not in unsure[fid]])
        previous = found[-1:] or previous
    finder.last, finder.notes = [], note_refs

    citations, quotes, seen = [], [], {}
    not_citations: list = []
    named: list = []                      # sentences naming a listed author with no citation of them
    mentions: list = []                   # each such name, for a writer to give passages for
    used_notes = set()
    held: list = []
    held_seen: dict = {}
    listed_text: dict = {}             # paragraph number -> (sentences, words cited in each)

    def hold(para, snippet, why, **extra):
        key = (paper_held.squash(para.text), paper_held.squash(snippet))
        held_seen[key] = held_seen.get(key, 0) + 1
        held.append({"id": _short_id("H", *key, held_seen[key]), "paragraph": para.number, "line": para.line,
                     "text": " ".join(snippet.split()), "why": why, **extra})

    titles = {plain(r["title"]).strip(" .,;:") for r in records if r["title"]}

    def new_id(prefix, *parts):
        seen[(prefix, parts)] = seen.get((prefix, parts), 0) + 1
        return _short_id(prefix, *parts, seen[(prefix, parts)])

    def entries_cover(ids):
        return set().union(*(paper_held.entry_words(r) for r in records if r["id"] in ids))

    def beside(rest: str, ids) -> list:
        """Words inside a citation's brackets or note that no cited entry accounts for."""
        rest = re.sub(r"\\\w*[Cc]ite\w*\*?(?:\[[^\]]*\])*\{[^}]*\}|@[\w:.-]+", " ", rest)
        rest = re.sub(r"(?i)\b(?:pp?|paras?|ch|chap|sec|vol|no|n|figs?|eq|table)\b\.?\s*[\dxivl]+(?:\s*[-\u2013]\s*\d+)?"
                      r"|:\s*\d+(?:\s*[-\u2013]\s*\d+)?|\[\^[^\]]*\]", " ", rest)
        # The citation's own words that its entry also holds, and its short page numbers, are the citation.
        written = set().union(*(set(paper_held.squash(r["raw"]).split()) for r in records if r["id"] in ids))
        own = written & set(paper_held.squash(rest).split()) | set(re.findall(r"(?<!\d)\d{1,3}(?!\d)", rest))
        return paper_held.leftover(rest, entries_cover(ids) | own)

    def analyse(para, footnote=False):
        text = para.text
        spans_q, trouble = quote_spans(text)
        spans = sentences(text, spans_q, para.links)
        if para.kind == "quote":
            trouble = []
        for note in trouble:
            problem("unreadable", para.line, f"{note}: {text[:120]}", "fix the quotation marks")
        inner = [] if para.kind == "quote" else spans_q
        finder.skipped = []
        found = [] if footnote else finder.find(text, inner, para.links, spans, trouble)
        if not footnote:
            for m in re.finditer(r"\[\^([^\]]+)\]", text):
                if m[1] not in note_refs:
                    problem("unreadable", para.line, f"footnote mark {m[0]} has no footnote",
                            "add the footnote or remove the mark")
                    continue
                used_notes.add(m[1])
                got, missing = note_refs[m[1]]
                if (got or missing) and not any(a <= m.start() < b for a, b, _ in inner):
                    found.append({"start": m.start(), "end": m.end(), "text": m[0], "style": "footnote",
                                  "reference_ids": [r["id"] for r in got], "missing": missing,
                                  "footnote": m[1]})
            found.sort(key=lambda c: c["start"])

        for note in trouble:
            problem("unreadable", para.line, note, "write the citation in a standard style")

        def sentence_text(a, b):
            covering = [s for s in spans if s[0] < b and a < s[1]] or [(a, b)]
            return text[covering[0][0]:covering[-1][1]], covering[0][0], covering[-1][1]

        used_notes.update(c["footnote"] for c in found if "footnote" in c)
        if not footnote and para.kind != "heading":
            for a, b in spans:
                cited_here = {r for c in found if a <= c["start"] < b for r in c["reference_ids"]}
                cited_names = {_unaccented(_surname(x)) for r in records if r["id"] in cited_here for x in r["authors"]}
                own_words = _without(text, (a, b), found)
                flat = [(i, u) for i in range(a, b) for u in _unaccented(text[i])]
                who: dict = {}                       # name -> (start, end, the listed works it could mean)
                for r in records:
                    for name in map(_surname, r["authors"]) if r["id"] not in cited_here else ():
                        # The author of a work cited here is not a second source, unless the words point at this one.
                        if _unaccented(name) in cited_names and not _points_at(own_words, r):
                            continue
                        at = re.search(rf"(?<![\w]){re.escape(_unaccented(name))}(?![\w])", "".join(u for _, u in flat))
                        if at:
                            start, end = flat[at.start()][0], flat[at.end() - 1][0] + 1
                            who.setdefault(name, (start, end, []))[2].append(r["id"])
                if who:
                    ids = {name: new_id("M", text[a:b], name) for name in who}
                    named.append({"line": para.line, "paragraph": para.number, "sentence": text[a:b].strip(),
                                  "names": list(who), "ids": list(ids.values())})
                    mentions.extend({"id": ids[name], "line": para.line, "paragraph": para.number, "text": text[s:e],
                                     "sentence": text[a:b], "sentence_start": a, "start": s, "end": e,
                                     "reference_ids": list(dict.fromkeys(works))}
                                    for name, (s, e, works) in who.items())
        for cite in found:
            sentence, s0, _ = sentence_text(cite["start"], cite["end"])
            # A mark that stands alone ("claim. (Smith 2020).") cites the sentence before it.
            index = next((i for i, s in enumerate(spans) if s[0] == s0), 0)
            if index and not re.search(r"[^\W\d_]", _without(text, spans[index], found)):
                sentence, s0, _ = sentence_text(spans[index - 1][0], cite["end"])
            cite.update(line=para.line, sentence=sentence, sentence_start=s0, block=para.kind == "quote",
                        paragraph=para.number, id=new_id("C", sentence, cite["text"]), quote_ids=[])
            citations.append(cite)

        if para.kind == "quote":
            inside = text
            for cite in reversed(found):
                inside = inside[:cite["start"]] + inside[cite["end"]:]
            inside = inside.strip(" .")  if not inside.strip().endswith(('"', "\u201d")) else inside.strip()
            inside = inside.strip().strip("\"\u201c\u201d").strip()
            entries = [(0, len(text), inside)] if _words(inside) else []
        else:
            entries = spans_q
        local = []
        for index, (a, b, words) in enumerate(entries):
            sentence = text if para.kind == "quote" else sentence_text(a, b)[0]
            s0, s1 = (0, len(text)) if para.kind == "quote" else sentence_text(a, b)[1:]
            near = [c for c in found if s0 <= c["start"] < s1]
            if para.kind != "quote" and near:
                prev_end = max([q[1] for q in entries[:index] if q[1] <= a] or [0])
                next_start = entries[index + 1][0] if index + 1 < len(entries) else len(text) + 1
                after = [c for c in near if b <= c["start"] < next_start]
                before = [c for c in near if prev_end <= c["start"] and c["end"] <= a]
                if after and (not before or re.fullmatch(r"[\s.,;:!?]{0,3}", text[b:after[0]["start"]])):
                    near = [after[0]]
                elif before:
                    near = [before[-1]]
            if not near and para.kind != "quote":
                following = next((s for s in spans if s[0] >= s1), None)
                if following and not re.search(r"[^\W\d_]", _without(text, following, found)):
                    near = [c for c in found if following[0] <= c["start"] < following[1]]
            quote = {"id": new_id("Q", words), "line": para.line, "text": words, "sentence": sentence,
                     "block": para.kind == "quote", "words": _words(words), "paragraph": para.number,
                     "title": plain(words).strip(" .,;:!?") in titles,
                     "start": a, "end": b, "citation_ids": [c["id"] for c in near]}
            for c in near:
                c["quote_ids"].append(quote["id"])
            quotes.append(quote)
            local.append(quote)

        # What is left of the paragraph, and what was passed over, is held.
        words = {r["id"]: set(re.findall(r"[^\W_]+", f"{' '.join(r['authors'])} {r['title']} {r['year']}".lower()))
                 for r in records}
        if footnote:
            own = set().union(*(words[r["id"]] for r in note_refs.get(para.fid, ([], []))[0])) \
                if note_refs.get(para.fid) else set()
            known = [own for _ in spans]
        else:
            known = [set().union(*(words[r] for c in found if a <= c["start"] < b for r in c["reference_ids"]))
                     for a, b in spans]
        covered = [(c["start"], c["end"]) for c in found] + [(a, b) for a, b, _ in (inner if not footnote else spans_q)]
        passed_over = list(finder.skipped)
        for entry in passed_over:
            at = text.find(entry["text"])
            if at >= 0:
                covered.append((at, at + len(entry["text"])))
        for entry in passed_over:
            hold(para, entry["text"], entry["why"])
            not_citations.append(entry)
        for words in unsure.get(para.fid, ()) if footnote else ():
            hold(para, words, "reads like a citation and has no one entry")
        for m in _RAISED.finditer(text) if footnote else ():
            hold(para, m[0], "a raised number in a note")
        if footnote:
            got, missing = note_refs.get(para.fid, ([], []))
            if got or missing:
                covered = [(0, len(text))]
        for a, b, why in paper_held.sweep(text, covered, spans, known):
            hold(para, text[a:b], why)
        for label, url, _ in para.links:
            if not re.match(r"(?i)(https?://|doi:|www\.|mailto:)", url):
                hold(para, label or url, "a link that is not a web address")
        for cite in found:
            if cite["reference_ids"] and cite["text"][:1] in "([" and not cite["text"].startswith("[^") \
                    and beside(cite["text"], cite["reference_ids"]):
                hold(para, cite["text"], "words beside a citation that no cited entry accounts for")
        if footnote and note_refs.get(para.fid, ([], []))[0]:
            rest = para.text
            for a, b, _ in reversed(spans_q):
                rest = rest[:a] + " " + rest[b:]
            if beside(rest, [r["id"] for r in note_refs[para.fid][0]]):
                hold(para, para.text, "words in a note that no cited entry accounts for")
        if not footnote:
            for entry in named:
                if entry["paragraph"] == para.number and not any(
                        h["paragraph"] == para.number for h in held):
                    hold(para, ", ".join(entry["names"]), "names a listed author without a citation")
        return found, local

    chains = _chains(body)
    parts: dict = {}                     # id(paragraph) -> its quotations
    cited_in: dict = {}                  # id(paragraph) -> its citations
    previous_body = None
    awaiting: list = []                  # block quotations still looking for a citation
    for para in body:
        if para.kind == "footnote":
            continue
        finder.line = para.line
        found, local = analyse(para)
        parts[id(para)] = local
        cited_in[id(para)] = found
        if awaiting:
            only_cites = found and not re.search(r"[^\W\d_]", _without(para.text, (0, len(para.text)), found))
            for quote in awaiting:
                if only_cites:
                    chosen = found
                    for c in chosen:
                        c["sentence"], c["block"] = quote["sentence"], True
                else:
                    chosen = []
                for c in chosen:
                    quote["citation_ids"].append(c["id"])
                    c["quote_ids"].append(quote["id"])
            awaiting = []
        if para.kind == "quote":
            for quote in local:
                if quote["citation_ids"]:
                    continue
                if previous_body and previous_body[0].text.rstrip().endswith(":") and previous_body[1]:
                    last = previous_body[1][-1]
                    if previous_body[0].text.rstrip()[:-1].endswith(last["sentence"].rstrip(": ")[-20:]):
                        quote["citation_ids"].append(last["id"])
                        last["quote_ids"].append(quote["id"])
                        continue
                awaiting.append(quote)
        else:
            previous_body = (para, found)

    by_id = {c["id"]: c for c in citations}
    for chain in chains:
        # The part that ends each paragraph carries on into the part that opens the next.
        linked = [parts.get(id(p), []) for p in chain]
        run = []
        for i, (before, after) in enumerate(zip(linked, linked[1:])):
            if before and after:
                after[0]["continues"] = before[-1]["id"]
                run += [before[-1], after[0]]
        run = list({q["id"]: q for q in run}.values())
        if not run:
            continue
        shared = run[-1]["citation_ids"] or [c for q in run for c in q["citation_ids"]]
        # "Smith (2020) writes," leading into the quotation cites all of it.
        at = body.index(chain[0])
        intro = body[at - 1] if at else None
        if intro is not None and intro.text.rstrip().endswith((":", ",")) and cited_in.get(id(intro)):
            shared = shared + [cited_in[id(intro)][-1]["id"]]
        for quote in run:
            for cid in dict.fromkeys(shared):
                if cid not in quote["citation_ids"]:
                    quote["citation_ids"].append(cid)
                    by_id[cid]["quote_ids"].append(quote["id"])

    for fid, notes in footnotes.items():
        finder.line = notes[0].line
        markers = [c for c in citations if c.get("footnote") == fid]
        for para in notes:
            _, local = analyse(para, footnote=True)
            for quote in local:
                quote["citation_ids"] = [c["id"] for c in markers]
                for c in markers:
                    c["quote_ids"].append(quote["id"])
        got, missing = note_refs[fid]
        if fid not in used_notes and (got or missing):
            text = " ".join(p.text for p in notes)
            citations.append({"id": new_id("C", text, fid), "line": notes[0].line, "text": text,
                              "style": "footnote", "sentence": text, "sentence_start": 0, "start": 0,
                              "end": len(text), "block": False, "quote_ids": [],
                              "reference_ids": [r["id"] for r in got], "missing": missing})

    cited = {rid for c in citations for rid in c["reference_ids"]}
    for record in records:
        record["cited"] = record["id"] in cited
        if not record["cited"]:
            warnings.append({"kind": "never_cited", "line": record["line"], "reference_id": record["id"],
                             "what": f"this reference is never cited: {record['raw']}"})
    for cite in citations:
        for name in cite["missing"]:
            problem("no_reference_entry", cite["line"], f"citation {cite['text']}: no reference entry for {name}",
                    "add the entry to the reference list, correct the citation, or cut it",
                    citation_id=cite["id"])
    in_order = [p for p in body if p.text]
    for para in in_order:
        raw = raws.get(para.number, "")
        read = {m for c in citations if c.get("paragraph") == para.number for m in c["missing"]}
        addresses = [url for _, url, _ in para.links if re.match(r"(?i)(https?://|doi:|www\.|mailto:)", url)]
        addresses += [a[6:] for a in para.also if a.startswith("link: ") and not a[6:].startswith("#")]
        addresses += [m[0].rstrip(".,;:") for m in _IDENTIFIER.finditer(raw)
                      if re.match(r"(?i)https?:|www\.|doi", m[0]) and m[0].rstrip(".,;:") not in para.text]
        for url in dict.fromkeys(addresses):
            if not refs.by_url(url) and url not in read:
                hold(para, url, "a link that is not matched to a reference entry")
        pictured = re.findall(r"!\[[^\]]*\](?:\([^)\s]*[^)]*\)|\[[^\]]*\])|(?i:<img\b[^>]*>)|\\includegraphics[^{]*\{[^}]*\}", raw) \
            if path.suffix.lower() in (".md", ".txt") else para.pictures
        for picture in pictured:
            hold(para, f"picture: {picture}", "a picture nobody read: does it name a source?")
    for quote in quotes:
        if not quote["citation_ids"] and not quote["title"]:
            hold(in_order[quote["paragraph"] - 1], quote["text"], "a quotation with no citation near it",
                 quote_id=quote["id"])
    if not citations:
        problem("nothing_found", 0, "no in-text citation was read, so nothing could be checked",
                "cite sources in a supported style")

    paragraphs = [{"paragraph": p.number, "kind": p.kind, "line": p.line, "text": p.text,
                   **({"raw": raws[p.number]} if p.number in raws else {}),
                   **({"also": p.also} if p.also else {}),
                   **({"footnote": p.fid} if p.fid else {}),
                   "view": raws.get(p.number, "") if raws else p.view} for p in in_order]
    for record in records:
        paragraphs.append({"paragraph": len(paragraphs) + 1, "kind": "reference_entry", "line": record["line"],
                           "text": " ".join(record["raw"].split()), "reference_id": record["id"],
                           **({"raw": raws[record["id"]]} if record["id"] in raws else {}),
                           **({"also": record["also"]} if record.get("also") else {})})
    flow = paragraphs[:len(in_order)]
    text = _visible("\n".join(line.strip("\n") for p in flow for line in
                              [p["view"], *(f"[also in the file here: {a}]" for a in p.get("also", []))]
                              if line)).strip()
    shown = set(paper_held.squash(_visible(" ".join(          # the paper's text, or a reference entry
        str(v) for p in paragraphs
        for k in (("text", "raw", "also") if p["kind"] == "reference_entry" else ("view", "also"))
        for v in (p.get(k, []) if k == "also" else [p.get(k, "")])))).split())
    not_shown = [word for word in file_words(path) if word not in shown]
    if not raws:                         # .md and .txt are the file itself; the rest is counted, copy by copy
        held_in_text = Counter(paper_held.squash(_visible(" ".join(
            [_unmarked_up(" ".join([p["view"], *p.get("also", [])])) for p in flow]
            + [p.text for p in section + headings]))).split())
        lost = Counter(paper_held.squash(_visible(_seen_text(path))).split()) - held_in_text
        not_shown = list(dict.fromkeys(not_shown + list(lost)))
    return {"paper": str(path.resolve()), "paper_sha256": sha256_file(path), "paragraphs": paragraphs,
            "not_shown": not_shown, "text": text,
            "held": held,
            "place": "paragraph" if path.suffix.lower() == ".docx" else "line",
            "citations": citations, "quotes": quotes, "references": records,
            "not_citations": not_citations, "named_without_citation": named, "mentions": mentions, "problems": problems, "warnings": warnings}


def _raw_texts(path: Path, body: list, records: list) -> dict:
    """A .md or .txt paper exactly as written, cut between the paragraphs so no line is left out."""
    if path.suffix.lower() not in (".md", ".txt"):
        return {}
    lines = path.read_bytes().decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    owners: dict = {}
    for para in body:
        owners.setdefault(para.line, para.number)
    for record in records:
        owners.setdefault(record["line"], record["id"])
    starts = sorted(owners)
    return {owners[line]: "\n".join(lines[(line - 1 if i else 0):(starts[i + 1] - 1 if i + 1 < len(starts)
                                                              else len(lines))])
            for i, line in enumerate(starts)}


def _points_at(words: str, ref: dict) -> bool:
    """Do these words give the year or the title of this entry?"""
    title = plain(ref["title"].split(":")[0]).strip(" .,;")
    return bool(ref["year"] and re.search(rf"(?<!\d){re.escape(str(ref['year']))}(?!\d)", words)
                or title and title in plain(words))


def _without(text: str, span: tuple, cites: list) -> str:
    """The words of one sentence with its citations taken out."""
    a, b = span
    out, at = [], a
    for c in cites:
        if a <= c["start"] < b:
            out.append(text[at:c["start"]])
            at = c["end"]
    out.append(text[at:b])
    return "".join(out)
