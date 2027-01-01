"""Read a bibliography and check each entry against the proof it carries.

Fails closed: an entry is "found" only when the record of its own DOI or arXiv
id, or the page it links to, confirms the title and every person it names. No
catalog is searched for a title. An entry with no such proof is "not_checked"
and says what to add; an entry that cannot be parsed is listed, and a lookup
that could not be completed is never a pass.

Records: Crossref, arXiv, DataCite and doi.org for identifiers; the page itself
for links and videos. Standard library only.
"""
from __future__ import annotations

import argparse
import difflib
import html
import ipaddress
import json
import re
import socket
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from html.parser import HTMLParser
from pathlib import Path

__all__ = ["Reference", "ReferenceResult", "HttpFetcher", "parse_references",
           "check_reference", "check_references", "default_fetch", "main"]

USER_AGENT = "concordance-reference-check/0.1 (bibliography verification tool)"
STATUSES = ("found", "found_wrong_details", "not_found", "not_checked")


@dataclass
class Reference:
    raw: str
    title: str
    authors: list
    year: int | None = None
    doi: str | None = None
    arxiv_id: str | None = None
    url: str | None = None
    kind: str = "unknown"  # article, book, preprint, web, video, repository, unknown
    venue: str = ""
    editors: bool = False  # the names in `authors` are editors
    host: str = ""  # a BibTeX booktitle
    series: str = ""  # a BibTeX series

    # Private parse state, outside the dataclass constructor and JSON fields.
    _bib_versions = None


@dataclass
class ReferenceResult:
    status: str
    note: str
    record: dict | None = None
    digital_url: str | None = None
    sources_tried: list = field(default_factory=list)
    subtitle_unconfirmed: bool = False  # confirm the subtitle from the source's own first page
    warnings: list = field(default_factory=list)
    needs_file_proof: dict | None = None  # title and authors, when only a source file can prove it
    book_name: dict | None = None  # "entry" and "record", when only the wording of the book's name differs
    no_author: bool = False  # the entry names no author, its link opened, and only its file is left to settle it


# ---------------------------------------------------------------- text folding

_LETTERS = str.maketrans({"\u00f8": "o", "\u0142": "l", "\u00e6": "ae", "\u0153": "oe",
                          "\u0111": "d", "\u00fe": "th", "\u00f0": "d", "\u0131": "i"})
_UMLAUTS = str.maketrans({"\u00e4": "ae", "\u00f6": "oe", "\u00fc": "ue",
                          "\u00c4": "Ae", "\u00d6": "Oe", "\u00dc": "Ue"})
_ARTICLES = ("the", "a", "an", "der", "die", "das", "le", "la", "les", "el", "los", "las", "il")


def norm(text: str) -> str:
    """Title and name comparison form: no case, accents, punctuation or mark style."""
    text = html.unescape(text or "")
    text = re.sub(r"<[^>]{1,40}>", "", text)
    text = unicodedata.normalize("NFKD", text.casefold())
    text = "".join(c for c in text if not unicodedata.combining(c)).translate(_LETTERS)
    text = re.sub(r"^\W*l['\u2019]", "", text)
    text = re.sub(r"['\u2019\u2018\u02bc\u02bb`\u00b4\u02be\u02bf]", "", text)
    text = text.replace("&", " and ").replace("+", " plus ").replace("#", " sharp ")
    return " ".join("".join(c if c.isalnum() else " " for c in text).split())


def _bare(text: str) -> str:
    words = norm(text).split()
    if len(words) > 1 and words[0] in _ARTICLES:
        words = words[1:]
    return " ".join(words)


def _same(a: str, b: str) -> bool:
    return bool(a) and bool(b) and (a == b or a.replace(" ", "") == b.replace(" ", ""))


_SUB_SPLIT = re.compile(r":\s+|\?\s+|\s+[-\u2013\u2014]{1,3}\s+|\u2014|\s*:(?=[A-Z])")
_TRAIL_PAREN = re.compile(r"\s*[\(\[][^()\[\]]*[\)\]]\s*\.?$")


# ------------------------------------------------------------------- names

_PARTICLES = {"van", "von", "de", "der", "den", "del", "della", "di", "da", "du", "le", "la",
              "al", "el", "ibn", "bin", "ben", "ter", "ten", "st"}
_CORPORATE = re.compile(r"\b(organi[sz]ation|institute|university|association|society|foundation|"
                        r"committee|council|commission|department|ministry|agency|center|centre|"
                        r"consortium|group|team|office|bureau|press|project|church|union)\b", re.I)
_ET_AL = re.compile(r"^(et\.?\s*al\.?|others|and others)$", re.I)


def _surname(name: str):
    """(surname tokens, given initials, was written 'Surname, Given')."""
    name = name.strip().strip(",;")
    name = re.sub(r"\s*\[[^\]]*\]", "", name)
    name = re.sub(r",?\s+(Jr|Sr|III|II|IV)\.?(?=$|,)", "", name)
    inverted = "," in name
    if inverted:
        family, given = name.split(",", 1)
    else:
        words = name.split()
        if len(words) > 1 and _CORPORATE.search(name):
            family, given = name, ""
        elif len(words) > 1 and re.fullmatch(r"[A-Z]{1,3}", words[-1]) and not words[0].isupper():
            family, given = " ".join(words[:-1]), words[-1]
        elif len(words) > 1:
            family, given = words[-1], " ".join(words[:-1])
        else:
            family, given = name, ""
    tokens = norm(family).split()
    core = [t for t in tokens if t not in _PARTICLES]
    return core or tokens, [w[0] for w in norm(given).split()], inverted


def _natural(name: str) -> str:
    """A record name as "Given Family"."""
    name = re.sub(r",?\s+(Jr|Sr|III|II|IV)\.?(?=$|,)", "", name.strip())
    if "," in name:
        family, given = name.split(",", 1)
        return f"{given.strip()} {family.strip()}"
    return name


def _name_in(cited: str, record_name: str) -> bool:
    """Is the cited surname in this record name, and in the place a surname goes?"""
    record_name = _natural(record_name)
    record_forms = {norm(record_name), norm(record_name.translate(_UMLAUTS))}
    for form in (cited, cited.translate(_UMLAUTS)):
        family, initials, inverted = _surname(form)
        if not family:
            continue
        for rec in record_forms:
            words = rec.split()
            if not all(t in words for t in family) and "".join(family) not in words:
                continue
            if _CORPORATE.search(cited):
                return True
            last = words[-len(family):] == family or words[-1] == "".join(family)
            if not inverted:  # "Given Family": the surname ends the record name
                if last or words[1:2] == ["of"] or sorted(norm(form).split()) == sorted(words):
                    return True
                continue
            # "Ashish, V." must not match the given name of "Ashish Vaswani"
            if len(words) > 1 and len(family) == 1 and words.index(family[0]) == 0 if family[0] in words else False:
                given = form.split(",", 1)[1]
                if not any(len(w) > 1 and w in words[1:] for w in norm(given).split()):
                    continue
            return True
    return False


_NICKNAMES = [set(group.split()) for group in (
    "robert bob rob bobby bert", "william bill will billy liam", "thomas tom tommy", "michael mike mick",
    "james jim jimmy jamie", "anthony tony antony", "elizabeth liz beth betty eliza", "katherine kate kathy catherine cathy",
    "richard dick rick rich", "margaret peggy meg maggie", "john jack johnny jon", "daniel dan danny", "david dave",
    "steven stephen steve", "christopher chris", "andrew andy drew", "edward ed eddie ted ned", "joseph joe",
    "samuel sam", "alexander alex sasha", "patricia pat trish", "patrick pat", "nicholas nick nicolas", "matthew matt",
    "gregory greg", "ronald ron", "donald don", "frederick fred alfred", "kenneth ken", "charles charlie chuck",
    "henry harry hank", "benjamin ben", "susan sue susie", "deborah debbie debra", "lawrence larry laurence")]


def _variant(a: str, b: str) -> bool:
    """A nickname, a short form or another spelling of the same given name."""
    if any(a in group and b in group for group in _NICKNAMES):
        return True
    if min(len(a), len(b)) >= 3 and (a.startswith(b) or b.startswith(a)):
        return True
    bones = lambda w: re.sub(r"(.)\1+", r"\1", w[0] + re.sub(r"[aeiouy]", "", w[1:]))
    return len(bones(a)) >= 3 and bones(a) == bones(b) or difflib.SequenceMatcher(None, a, b).ratio() >= 0.8


def _given(cited: str, person: str) -> str:
    """How a cited given name sits with a record name: "same", "variant" or "conflicts"."""
    family, initials, _ = _surname(cited)
    if not initials or _CORPORATE.search(cited):
        return "same"
    theirs = [w for w in norm(_natural(person)).split() if w not in family and w not in _PARTICLES]
    if not theirs:
        return "same"
    given = cited.split(",", 1)[1] if "," in cited else " ".join(cited.split()[:-1])
    if not "," in cited and re.fullmatch(r".+\s[A-Z]{1,3}", cited.strip()):  # "Vaswani A"
        given = cited.split()[-1]
    full = [w for w in norm(given).split() if len(w) > 2 and w not in _PARTICLES
            and not re.search(rf"\b{w.upper()}\b", given)]
    if not full:
        return "same" if initials[0] in {w[0] for w in theirs} else "conflicts"
    first = full[0] if norm(given).split()[0] == full[0] else None
    if first is None:  # "J. Harold": the initial leads
        return "same" if initials[0] in {w[0] for w in theirs} or full[0] in theirs else "conflicts"
    if first in theirs or first in {w[0] for w in theirs if len(w) == 1} or \
            any(len(w) == 1 and w == first[0] for w in theirs):
        return "same"
    if any(_variant(first, w) for w in theirs if len(w) > 1):
        return "variant"
    return "conflicts"


def _cited_names(ref: Reference) -> list:
    return [a for a in ref.authors if a.strip() and not _ET_AL.match(a.strip())]


def _people(ref: Reference, record: dict) -> list:
    """The names in a record that may satisfy the cited names."""
    authors, editors = record.get("authors") or [], record.get("editors") or []
    if ref.editors:
        return editors + authors
    return authors or editors


def _named(ref: Reference, cited: str, record: dict) -> list:
    """The record's names that carry this surname."""
    people = _people(ref, record)
    if len(record.get("authors") or []) == 1:
        people = people + [n for n in record.get("alt_names") or [] if "(" not in n]
    return [p for p in people if _name_in(cited, p)]


def _missing_names(ref: Reference, record: dict) -> list:
    """Cited names the record lacks, including a right surname with another given name."""
    missing = []
    for cited in _cited_names(ref):
        matches = _named(ref, cited, record)
        if not matches:
            missing.append(cited)
        elif all(_given(cited, p) == "conflicts" for p in matches):
            missing.append(f"{cited} (the record has {matches[0]})")
    return missing


def _variant_names(ref: Reference, record: dict) -> list:
    """Cited names that only fit the record as a nickname or another spelling."""
    out = []
    for cited in _cited_names(ref):
        matches = _named(ref, cited, record)
        if matches and all(_given(cited, p) != "same" for p in matches) and any(
                _given(cited, p) == "variant" for p in matches):
            out.append(f"{cited} (the record has {matches[0]})")
    return out


# ------------------------------------------------------------------ parsing

_ACCENTS = {"'": "\u0301", "`": "\u0300", "^": "\u0302", '"': "\u0308", "~": "\u0303",
            "=": "\u0304", ".": "\u0307", "c": "\u0327", "v": "\u030c", "u": "\u0306",
            "H": "\u030b", "k": "\u0328", "r": "\u030a", "d": "\u0323"}
_SPECIAL = {"ss": "\u00df", "o": "\u00f8", "O": "\u00d8", "l": "\u0142", "L": "\u0141",
            "ae": "\u00e6", "AE": "\u00c6", "oe": "\u0153", "OE": "\u0152", "aa": "\u00e5",
            "AA": "\u00c5", "i": "i", "j": "j"}


def _delatex(value: str) -> str:
    value = re.sub(r"\\(ss|AE|ae|OE|oe|AA|aa|O|o|L|l|i|j)(?![A-Za-z])(\{\})?\s?",
                   lambda m: _SPECIAL[m.group(1)], value)
    accent = lambda m: (m.group(2) or m.group(3)) + _ACCENTS[m.group(1)]
    value = re.sub(r"\\([`'^\"~=.])\s*(?:\{\s*([A-Za-z])\s*\}|([A-Za-z]))", accent, value)
    value = re.sub(r"\\([cvuHkrd])(?:\s*\{\s*([A-Za-z])\s*\}|\s+([A-Za-z]))", accent, value)
    value = re.sub(r"\\(?:url|emph|textit|textbf|textsc|texttt|textrm|mbox|enquote)\s*", "", value)
    value = re.sub(r"\\([&%_$#{}])", r"\1", value)
    value = value.replace("---", "\u2014").replace("--", "\u2013").replace("~", " ")
    value = value.replace("``", "\u201c").replace("''", "\u201d")
    value = re.sub(r"\\[A-Za-z]+\s*", "", value).replace("{", "").replace("}", "")
    return " ".join(unicodedata.normalize("NFC", value).split())


def _closing(text: str, start: int) -> int | None:
    """Index of the bracket closing the one at `start`."""
    opener = text[start]
    closer = "}" if opener == "{" else ")"
    depth, i = 0, start
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == opener:
            depth += 1
        elif c == closer:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _bib_fields(body: str, strings: dict) -> dict:
    fields, i = {}, body.find(",") + 1
    if i == 0:
        return fields
    name_re = re.compile(r"[\s,]*([A-Za-z][\w:+-]*)\s*=\s*")
    while True:
        m = name_re.match(body, i)
        if not m:
            break
        i, pieces = m.end(), []
        while i < len(body):
            if body[i] == "{":
                end = _closing(body, i)
                if end is None:
                    return None
                pieces.append(body[i + 1:end])
                i = end + 1
            elif body[i] == '"':
                j, depth = i + 1, 0
                while j < len(body) and not (body[j] == '"' and depth == 0 and body[j - 1] != "\\"):
                    depth += (body[j] == "{") - (body[j] == "}")
                    j += 1
                pieces.append(body[i + 1:j])
                i = j + 1
            else:
                word = re.match(r"[^,#\s]+", body[i:])
                if not word:
                    break
                pieces.append(strings.get(word.group().lower(), word.group()))
                i += word.end()
            joiner = re.match(r"\s*#\s*", body[i:])
            if not joiner:
                break
            i += joiner.end()
        if m.group(1).lower() in fields:
            return None  # a repeated field: which one is meant cannot be known
        fields[m.group(1).lower()] = "".join(pieces)
    return fields if re.fullmatch(r"[\s,]*", body[i:]) else None


def _bib_names(value: str) -> list:
    names, depth, current = [], 0, ""
    for token in re.split(r"(\{|\}|\s+and\s+)", value):
        if token == "{":
            depth += 1
        elif token == "}":
            depth -= 1
        if depth == 0 and re.fullmatch(r"\s+and\s+", token):
            names.append(current)
            current = ""
        else:
            current += token
    names.append(current)
    cleaned = [_delatex(n) for n in names]
    return ["et al." if n == "others" else n for n in cleaned if n]


def _bib_reference(kind: str, fields: dict, raw: str) -> Reference | None:
    get = lambda key: _delatex(fields.get(key, ""))
    url = fields.get("url") or ""
    if not url and "http" in fields.get("howpublished", ""):
        url = fields["howpublished"]
    url = re.sub(r"\\url\s*|[{}]|\\(?=[_%#&~])", "", url).strip()
    blob = " ".join([url, fields.get("doi", ""), fields.get("note", ""), fields.get("journal", ""),
                     fields.get("howpublished", "")])
    doi = _find_doi(fields.get("doi", "").replace("\\_", "_")) or _find_doi(blob)
    arxiv = _find_arxiv(blob)
    eprint = re.sub(r"(?i)^arxiv:", "", get("eprint"))
    prefix = (get("archiveprefix") or get("eprinttype")).lower()
    if eprint and (prefix == "arxiv" or (not prefix and re.match(r"\d{4}\.\d{4,5}", eprint))):
        arxiv = re.sub(r"(?i)^arxiv:|v\d+$", "", eprint)
    if url and (_find_doi(url) or _find_arxiv(url)):
        url = ""
    title = get("title").rstrip(".")
    if get("subtitle"):
        title = f"{title}: {get('subtitle')}"
    authors = _bib_names(fields.get("author", ""))
    editors = not authors and bool(fields.get("editor"))
    if editors:
        authors = _bib_names(fields["editor"])
    year = re.search(r"(1[4-9]|20)\d\d", get("year") or get("date"))
    if not (title or url or doi or arxiv):
        return None
    mapped = {"article": "article", "inproceedings": "article", "conference": "article",
              "book": "book", "inbook": "book", "incollection": "book", "phdthesis": "book",
              "mastersthesis": "book", "techreport": "book", "booklet": "book"}.get(kind, "unknown")
    if arxiv:
        mapped = "preprint"
    elif url and not doi and mapped == "unknown":
        mapped = _url_kind(url)
    venue = get("journal")
    if arxiv:
        # Only a whole archive label for this preprint can stand in for a journal.
        label = venue.removesuffix(".")
        match = _ARXIV.fullmatch(re.sub(r" \[[a-z]+(?:-[a-z]+)?\.[A-Z]{2}\]$", "", label))
        if re.fullmatch(r"(?i)arxiv(?: preprint| e-prints)?", label) or match and match[1].casefold() == arxiv.casefold():
            venue = ""
    else:
        venue = venue or get("booktitle") or get("publisher")
    return Reference(raw, title, authors, int(year.group()) if year else None, doi, arxiv,
                     url or None, mapped, venue, editors, get("booktitle"), get("series"))


def _parse_bibtex(text: str):
    refs, unparsed, outside, strings = [], [], [], {}
    starts = list(re.finditer(r"@\s*([A-Za-z]+)\s*(?=[{(])", text))
    cursor = 0
    for index, m in enumerate(starts):
        if m.start() < cursor:
            continue
        outside.append(text[cursor:m.start()])
        limit = starts[index + 1].start() if index + 1 < len(starts) else len(text)
        end = _closing(text[:limit], m.end())
        kind = m.group(1).lower()
        if end is None:
            # broken: keep it up to the next entry (or blank line) so nothing is swallowed
            blank = re.compile(r"\n\s*\n").search(text, m.end(), limit)
            cursor = blank.start() if blank else limit
            last = text[m.start():cursor].rstrip()
            tail = []
            while "\n" in last and not re.search(r"[={}\",]", last.rsplit("\n", 1)[1]):
                last, line = last.rsplit("\n", 1)
                tail.insert(0, line)
            unparsed.append(last.strip())
            outside.append("\n".join(tail))
            continue
        cursor = end + 1
        body, raw = text[m.end() + 1:end], text[m.start():end + 1]
        if kind in ("comment", "preamble"):
            continue
        if kind == "string":
            strings.update(_bib_fields("," + body, strings) or {})
            continue
        fields = _bib_fields(body, strings)
        ref = None if fields is None else _bib_reference(kind, fields, raw)
        if ref is None:
            unparsed.append(raw)
        else:
            # Snapshot only the identifiers resolved with this entry's @string definitions.
            ref._bib_versions = tuple(_stated_versions(fields))
            refs.append(ref)
    outside.append(text[cursor:])
    rest = "\n\n".join(outside)
    rest = "\n".join(l for l in rest.splitlines()
                     if not l.lstrip().startswith(("%", "```")) and l.strip(" \t,;"))
    if rest:
        more, bad = _parse_plain(rest)
        refs += more
        unparsed += bad
    return refs, unparsed


_HEADINGS = {"references", "reference list", "bibliography", "works cited", "work cited", "sources",
             "primary sources", "secondary sources", "further reading", "selected bibliography",
             "select bibliography", "literature cited", "cited works", "web sources", "online sources"}
_MARKER = re.compile(r"^\s*(?:\[\^?(\d{1,3})\]:?|\((\d{1,3})\)|(\d{1,3})[.)](?=\s)|[-*+\u2022](?=\s))\s*")
_YEAR = r"(?:1[4-9]\d\d|20\d\d)"
_HAS_YEAR = re.compile(rf"\b{_YEAR}[a-z]?\b|\bn\.\s?d\.")
_URL = re.compile(r"(?:https?://|www\.)[^\s<>\"\u201c\u201d]+", re.I)
_AUTHOR_START = re.compile(
    r"^(?:(?:(?:van|von|de|der|den|del|al|le|la|du|da|ibn)[ -])*[A-Z\u00c0-\u00de][^\s,.]*,\s+[A-Z\u00c0-\u00de]"
    r"|(?:[A-Z]\.\s?){1,3}[A-Z\u00c0-\u00de][\w'\u2019-]+[,.]"
    r"|[\u2014\u2013-]{3}|[A-Z][\w'-]+ et al\.)")
def _is_heading(line: str) -> bool:
    text = line.strip()
    if re.match(r"#{1,6}\s", text):
        # "# Fake, J. (2020). A title." is a reference hiding behind a heading mark
        words = text.lstrip("# ")
        return not (_HAS_YEAR.search(words) and len(words.split()) > 3 or _AUTHOR_START.match(words))
    if re.fullmatch(r"[-=_*]{3,}", text):
        return True
    return text.strip("*_: ").lower() in _HEADINGS


# "same author as the entry before": a run of dashes, or one long dash followed by . or ,
_SAME_AUTHOR = re.compile(r"^(?:(?:[\u2014\u2013-]{2,}|_{3,})[.,]?|[\u2014\u2013][.,])\s*")


# how a finished reference ends: stop, bracket, quote, link, identifier, year or page range
_FINISHED = re.compile(r"(?i)([.?!)\]\"\u201d]|https?://\S+|www\.\S+|10\.\d{4,9}/\S+|arxiv\s*:\s*\S*\d"
                       rf"|\b{_YEAR}[a-z]?|\b\d+\s*[-\u2013]\s*\d+|\b(?:Press|Books|Verlag))$")
_PLACE = r"(?:St\. )?[A-Z][\w'-]+(?: [A-Z][\w'-]+){0,2}(?:, [A-Z]{2})?: "
_PUBLISHER = re.compile(r"\b(Press|Publish\w*|Books|Verlag|University|Brill|Sons)\b")
_LINK = re.compile(r"(?i)(?:\bdoi\s*:\s*)?(?:https?://|www\.)\S+|\b(?:arxiv\.org|doi\.org)/\S+|\bdoi\s*:\s*10\.\S+|\b10\.\d{4,9}/\S+"
                   r"|\barxiv\s*:\s*\S+(?:\s*\[[^\]]*\])?")
_ADDED = r"(?:Translated by|Translated from|Trans\.|Edited by|Rev\.|Revised|\d+(?:st|nd|rd|th) ed|Reprint|First published|Original)"


def _is_tail(line: str, current: str) -> bool:
    """A line that can only be the end of the entry above: a link, an imprint, a journal locator."""
    bare = re.sub(r"(?i)\b(available (at|online)|retrieved( [^.]*)? from|accessed [^.]*)\b:?", "", _LINK.sub("", line))
    if not re.search(r"\w", bare):
        # a DOI or arXiv id is checked against the title above; a plain link would not be
        return bool(re.search(r"(?i)doi\.org/|arxiv|\bdoi\s*:|^10\.", line)) and not _LINK.search(current)
    if re.match(rf"(?:{_ADDED}|pp\.|Vol\.|Accessed|Retrieved|Available)\b|(?:{_ADDED})(?=\s)", line):
        return True
    if re.match(r"In ", line) and re.search(r"pp\.|Proceedings|\(Eds?\.|, eds?\b", line):
        return True
    if re.match(rf"{_PLACE}[^.]*\b(?:Press|Publish\w*|Books|University|Verlag|Brill|Sons)\b[^.]*(?:\.\s*)?$",
                _LINK.sub("", line).strip()):
        return True
    return bool(re.match(r"[A-Z][^.?!]*, \d+(?:\s*\(\d+(?:[-\u2013]\d+)?\))?[,:] ?(?:pp\. )?\d+(?:[-\u2013]\d+)?\.?$",
                         _LINK.sub("", line).strip()))


def _looks_like_start(line: str) -> bool:
    if line[:1].islower() or not line[:1].isalpha() or _AUTHOR_START.match(line) or _URL.search(line):
        return True
    if re.search(rf"\(({_YEAR}|n\.\s?d\.)|\[[A-Z]", line):
        return True
    sentences = _sentences(line)
    return len(sentences) >= 2 and _looks_like_authors(sentences[0])


def _starts_new(current: str, line: str, indented: bool, hanging: bool, blank_style: bool) -> bool:
    text = line.strip()
    if _SAME_AUTHOR.match(text):
        return True
    if re.match(r"(?!(?:Translated|Edited|Reprinted|Written|Revised|Published) by )[A-Z][^.]*? by [A-Z][\w'-]+"
                r"(?: [A-Z][\w'.-]*){0,3}\.?(?: \d{4}\.?)?$", text) and current.rstrip()[-1:] not in ",:;-&(":
        return True
    if hanging:
        return not indented
    current = current.rstrip()
    # an author's initial or "St." at the end of a line is a wrap, not the end of a reference
    wrapped_name = (re.search(r"(?:^|[\s.])[A-Z]\.$|\b(?:St|Dr|vol|no|pp|ed|trans|Rev)\.$", current)
                    and not _HAS_YEAR.search(current) and len(_sentences(current)) < 2)
    if _FINISHED.search(current) and not wrapped_name:
        if _is_tail(text, current):
            return False
        # blank lines already separate the entries, so a plain second line is a wrap
        return not blank_style or _looks_like_start(text)
    if " by " in current and re.search(r" by [A-Z]", current) and re.search(r" by [A-Z]", text):
        return True
    return bool(_AUTHOR_START.match(text) and _HAS_YEAR.search(text) and _HAS_YEAR.search(current)
                and current[-1:] not in ",:;-/(&" and not current.endswith(" and"))


def _split_entries(text: str) -> list:
    lines = [l.replace("\u00a0", " ").rstrip() for l in text.splitlines()]
    blocks, block = [], []
    for line in lines:
        if not line.strip() or _is_heading(line) or line.lstrip().startswith("```"):
            if block:
                blocks.append(block)
            block = []
            if _is_heading(line):
                blocks.append(None)  # numbering starts again
        else:
            block.append(line)
    if block:
        blocks.append(block)
    real = [b for b in blocks if b]
    blank_style = len(real) >= 2 and max(len(b) for b in real) <= 4
    # hanging indents: entries start at the margin and their wrapped lines are indented

    entries, number = [], None
    for blk in blocks:
        if blk is None:
            number = None
            continue
        current, indent0 = "", False
        hanging = any(a[:1] not in " \t" and b[:1] in " \t" and not _MARKER.match(b) for a, b in zip(blk, blk[1:]))
        for line in blk:
            m = _MARKER.match(line)
            if m:
                digits = m.group(1) or m.group(2) or m.group(3)
                if (not m.group(3) or not current or number is None
                        or int(digits) == 1 or number < int(digits) <= number + 3):
                    entries.append(current)
                    current, indent0 = line[m.end():].strip(), False
                    number = int(digits) if digits else number
                    continue
            indented = line[:1] in " \t"
            if not current:
                current, indent0 = line.strip(), indented
            elif _starts_new(current, line, indented and not indent0, hanging and not indent0, blank_style):
                entries.append(current)
                current, indent0 = line.strip(), indented
            elif (_URL.search(current.split()[-1]) and current.endswith(("/", "-", "_", "="))
                    and " " not in line.strip() and not _URL.search(line)):
                current += line.strip()
            else:
                current += " " + line.strip()
        entries.append(current)
    return [e.strip() for e in entries if e.strip()]


def _find_doi(text: str) -> str | None:
    m = re.search(r"\b10\.[\dxX]{4,9}/[^\s\"<>\u201c\u201d]+", text or "")
    if not m:
        return None
    doi = m.group().rstrip(".,;:'")
    while doi and doi[-1] in ")]}" and doi.count(doi[-1]) > doi.count({")": "(", "]": "[", "}": "{"}[doi[-1]]):
        doi = doi[:-1].rstrip(".,;:")
    return doi


_ARXIV_ID = r"[\dXx]{4}\.[\dXx]{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7}"
_ARXIV = re.compile(
    r"(?:arxiv\s*[:.]\s*|arxiv\.org/(?:abs|pdf|html)/|arxiv preprint\s+)(?:arxiv:)?"
    rf"({_ARXIV_ID})(?:v\d+)?", re.I)


def _find_arxiv(text: str) -> str | None:
    m = _ARXIV.search(text or "")
    return m.group(1) if m else None


def _stated_versions(fields: dict):
    """(field, arXiv id, version) for each identifying BibTeX field that states one."""
    prefix = (_delatex(fields.get("archiveprefix", "")) or _delatex(fields.get("eprinttype", ""))).lower()
    m = re.fullmatch(rf"(?i)(arxiv\s*:\s*)?({_ARXIV_ID})v(\d+)", _delatex(fields.get("eprint", "")))
    if m and (prefix == "arxiv" or (not prefix and (m[1] or re.match(r"\d{4}\.", m[2])))):
        yield "eprint", m[2], m[3]
    doi = rf"(?i)(?:doi\s*:\s*)?10\.48550/arxiv\.({_ARXIV_ID})v(\d+)"
    for name in ("journal", "howpublished", "url", "doi"):
        value = fields.get(name, "")
        value = _delatex(value) if name == "journal" else re.sub(r"\\url\s*|[{}]|\\(?=[_%#&~])", "", value).strip()
        value = re.sub(r" \[[a-z]+(?:-[a-z]+)?\.[A-Z]{2}\]$", "", value.rstrip("."))
        try:  # only a link's path identifies the work, never its query or fragment
            parts = urllib.parse.urlsplit(value if "://" in value else "//" + value)
            host = (parts.hostname or "").removeprefix("www.")
            path = urllib.parse.unquote(parts.path)
        except ValueError:
            host = ""
        if host in ("arxiv.org", "export.arxiv.org"):
            m = re.fullmatch(rf"(?i)/(?:abs|pdf|html)/({_ARXIV_ID})v(\d+)(?:\.pdf)?/?", path)
        elif host in ("doi.org", "dx.doi.org"):
            m = re.fullmatch(doi, path.lstrip("/"))
        else:
            m = re.fullmatch(doi, value)
            label, version = _ARXIV.fullmatch(value), re.search(r"(?i)v(\d+)$", value)
            if label and version:
                yield name, label[1], version[1]
        if m:
            yield name, m[1], m[2]


def _version_conflict(ref: Reference) -> str:
    """What to fix when one BibTeX entry states two versions of an arXiv work, else ""."""
    stated = ref._bib_versions
    if stated is None:  # A caller can construct a Reference directly from a standalone entry.
        raw = ref.raw.strip()
        start = re.match(r"@\s*[A-Za-z]+\s*[{(]", raw)
        fields = _bib_fields(raw[start.end():-1], {}) if start else None
        stated = _stated_versions(fields or {})
    works = {}
    for name, ident, version in stated:
        works.setdefault(ident.casefold(), (ident, {}))[1].setdefault(int(version), []).append(name)
    for ident, versions in works.values():
        if len(versions) > 1:
            said = " and ".join(f"v{v} ({', '.join(names)})" for v, names in sorted(versions.items()))
            return (f"the entry gives different versions of arXiv:{ident}: {said}; "
                    "correct it to the one version you read")
    return ""


def _url_kind(url: str) -> str:
    host = (urllib.parse.urlsplit(url).hostname or "").lower().removeprefix("www.").removeprefix("m.")
    if host in ("youtube.com", "youtu.be", "vimeo.com"):
        return "video"
    if host in ("github.com", "gitlab.com", "bitbucket.org", "codeberg.org"):
        return "repository"
    return "web"


_ABBREV = {"st", "mr", "mrs", "dr", "vs", "vol", "no", "pp", "ed", "eds", "trans", "rev", "jr",
           "sr", "ca", "cf", "mt", "ft", "prof", "fr", "approx", "etc"}
_INVERTED = re.compile(r"^(?:(?:van|von|de|der|den|del|al|le|la|du|da|ibn)[ -])*[^\s,.]+, ")


_LOWER_VENUES = r"arXiv|bioRxiv|medRxiv|chemRxiv|eLife|mBio|mSystems|mSphere|npj|eNeuro|eScholarship|iScience|iScientist"


def _sentences(text: str) -> list:
    """Split on sentence ends, keeping initials and common abbreviations together."""
    parts, start = [], 0
    pattern = (r"([.?!])[\u201d\"\u2019']?\s+(?=[A-Z0-9\u00c0-\u00de\u0141\u0160\u017d\u201c\"\u2018'\[(\u2014]"
               rf"|(?:{_LOWER_VENUES})\b)")
    for m in re.finditer(pattern, text):
        before = text[start:m.start()]
        word = re.search(r"[\w'-]*$", before).group()
        first = not parts
        if m.group(1) == ".":
            if len(word) == 1 and word.isupper():
                rest = text[m.end():]
                inverted = _INVERTED.match(before) or re.match(r"(?:[A-Z][^\s,.]+ ){1,3}[A-Z][^\s,.]+, [A-Z]\.", before)
                if not (first and inverted and not re.match(r"[A-Z]\.|(and|&) ", rest)):
                    continue
            elif word.lower() in _ABBREV and not (first and word.lower() in ("ed", "eds", "jr", "sr")):
                continue
        keep = m.group(1) != "." or (len(word) == 1 and word.isupper())
        end = m.start() + (1 if keep else 0)
        parts.append(text[start:end].strip())
        start = m.end()
    tail = text[start:].strip()
    if not re.search(r"(^|[\s.])[A-Z]\.$", tail):
        tail = tail.rstrip(".")
    parts.append(tail)
    return [p for p in parts if p]


_STOP = {"a", "an", "the", "of", "in", "on", "is", "are", "to", "for", "how", "why", "what",
         "with", "from", "at", "as", "its"}


def _looks_like_authors(segment: str) -> bool:
    segment = re.sub(r",\s*(eds?|editors?)\.?$", "", segment)
    if re.search(r"\bet al\b|\bEds?\b|, [A-Z]\.|^(?:[A-Z]\.\s?)+[A-Z]|[\u2014-]{3}", segment):
        return True
    chunks = [c for c in re.split(r",|&|;|\band\b", segment) if c.strip()]
    if not chunks or re.search(r"\d|:|\?", segment):
        return False
    for chunk in chunks:
        words = chunk.replace(".", " ").split()
        if not words or len(words) > (6 if _CORPORATE.search(chunk) else 4):
            return False
        for w in words:
            if len(w) == 1 and w.isupper():
                continue  # an initial, not the word "a"
            if w.lower() in _STOP and w.lower() not in _PARTICLES:
                return False
            if w[0].islower() and w.lower() not in _PARTICLES and not w.startswith("al-"):
                return False
    return True


_LOWER_NAME = re.compile(r"(?:bell hooks|danah boyd|e\.? ?e\.? cummings|[a-z]{2,12})")


def _odd_name(segment: str) -> bool:
    """A one-word or lowercase name such as eBird, 3Blue1Brown, psf or bell hooks."""
    return bool(_LOWER_NAME.fullmatch(segment) or re.fullmatch(r"(?=\S*[a-z])(?=\S*[A-Z0-9])\S*[a-z0-9][A-Z]\S*", segment))


def _split_authors(segment: str):
    """(names, names_are_editors)."""
    segment = segment.strip().strip(",;:")
    editors = bool(re.search(r"\(Eds?\.?\)|,\s*(eds?\.?|editors?)\s*$", segment))
    segment = re.sub(r"\s*\(Eds?\.?\)\.?|,\s*(eds?\.?|editors?)\s*$", "", segment)
    segment = re.sub(r"\s*\[[^\]]*\]", "", segment).strip().strip(",;")
    etal = bool(re.search(r",?\s*\bet\.? al\b\.?", segment))
    segment = re.sub(r",?\s*(\bet\.? al\b\.?|\.\s\.\s\.|\u2026)", "", segment).strip().strip(",;")
    if segment.endswith(".") and not re.search(r"(^|[\s.-])[A-Z]\.$", segment):
        segment = segment[:-1]
    parts = [p.strip() for p in re.split(r"\s*(?:;|,|&|\band\b)\s*", segment) if p.strip()]
    initials = lambda p: 0 < len(re.findall(r"[^\s.-]+", p)) <= 4 and all(
        len(w) == 1 and w.isupper() for w in re.findall(r"[^\s.-]+", p))
    names = []
    # "Abou El Fadl, K." and "Schussler Fiorenza, Elisabeth": a surname of several words
    long_family = (len(parts) == 2 and "," in segment and 1 < len(parts[0].split()) <= 4
                   and not re.search(r"\b\w\.|\b(and|&)\b", parts[0]) and len(parts[1].split()) == 1)
    if len(parts) > 1 and not initials(parts[0]) and not re.match(r"(?:[A-Z]\.\s?)+\s", parts[0]) \
            and initials(parts[1]):
        for part in parts:
            if initials(part) and names and "," not in names[-1]:
                names[-1] += ", " + part
            else:
                names.append(part)
    elif long_family and not _CORPORATE.search(segment):
        names = [f"{parts[0]}, {parts[1]}"]
    elif len(parts) > 1 and _INVERTED.match(segment) and not _CORPORATE.search(segment):
        names = [f"{parts[0]}, {parts[1]}"] + parts[2:]
    else:
        names = [p for p in parts if not re.fullmatch(r"(Jr|Sr|III|II|IV)\.?", p)]
    if etal:
        names.append("et al.")
    return names, editors


def _clean_title(title: str) -> str:
    title = title.strip().strip("*_").strip()
    title = re.sub(r"\s*\[(Video|Computer software|Software|Web ?page|Blog post|Preprint|Data ?set)[^\]]*\]", "", title, flags=re.I)
    title = re.sub(r"\s*\((\d+(st|nd|rd|th)|Rev\.?|Revised|New)\s*(ed\.?|edition)?[^)]*\)", "", title, flags=re.I)
    title = re.sub(r",\s*(edited|translated|trans\.|ed\.)\s.*$", "", title)
    title = title.strip().strip("*_").strip(" ,;:")
    if title.endswith(".") and not re.search(r"(^|[\s.])[A-Z]\.$", title):
        title = title[:-1]
    return title.strip("\u201c\u201d\"*_ ")


_QUOTED = (re.compile(r"\u201c(.+?)\u201d(?![\w])"), re.compile(r'"(.+?)"(?![\w])'),
           re.compile(r"(?<![\w])\u2018(.+?)\u2019(?![\w])"), re.compile(r"(?<![\w])'(.+?[.,]?)'(?![\w])"))


def _fields(text: str):
    """(title, author segment) from an entry with identifiers and links removed."""
    apa = re.match(rf"^(.*?)\s*\(({_YEAR}[a-z]?(?:,[^)]*)?|n\.\s?d\.)\)[.,:]?\s*(.*)$", text)
    if apa and not re.search(r"[\u201c\"]", apa.group(1)) and not re.fullmatch(r"\d+([-\u2013]\d+)?\.?", apa.group(3).strip()):
        head, rest = apa.group(1).strip(), apa.group(3).strip()
        if not re.search(r"\w", rest):
            if " by " in head:
                title, names = head.rsplit(" by ", 1)
                return title, names
            return head, ""
        quoted = re.match(r"[\u201c\"](.+?)[\u201d\"]", rest)
        title = quoted.group(1) if quoted else _sentences(rest)[0]
        if not head:
            return title, ""
        if _looks_like_authors(head.rstrip(".")) or _AUTHOR_START.match(head) or _odd_name(head.rstrip(".")):
            return title, head
        return head.rstrip("."), ""  # "Page title. (2020). Site."
    for pattern in _QUOTED:
        for m in pattern.finditer(text):
            before = text[:m.start()].rstrip()
            before = re.sub(rf"\(?\b{_YEAR}\b\)?[.,]?$", "", before).rstrip()
            inner = m.group(1)
            closes = inner.endswith((".", ",", "?", "!")) or text[m.end():m.end() + 1] in (".", ",", "", " ", "(")
            if (not before or before.endswith((".", ",", ":"))) and closes and len(inner) > 2:
                return inner.rstrip(".,"), before
    note = re.match(rf"^(.*?)\s*\((?:[^()]*?[:,]\s*)?{_YEAR}\)", text)
    if note and re.search(rf"\([^()]*:[^()]*{_YEAR}\)", text):
        parts = note.group(1).split(", ")
        count = 0
        while count < len(parts) - 1 and _looks_like_authors(parts[count]):
            count += 1
        if count:
            return ", ".join(parts[count:]), ", ".join(parts[:count])
    # "psf. requests": a lowercase name followed by a lowercase title
    lower = re.match(r"^([a-z]{2,12}|bell hooks)\.\s+(\S.*)$", text)
    if lower:
        return _sentences(lower.group(2))[0], lower.group(1)
    segments = _sentences(text)
    while segments and re.fullmatch(rf"\(?{_YEAR}[a-z]?\)?|n\.\s?d\.?", segments[-1]):
        segments.pop()
    if not segments:
        return "", ""
    if len(segments) > 1 and (_looks_like_authors(segments[0]) or _odd_name(segments[0])):
        rest = [s for s in segments[1:] if not re.fullmatch(rf"{_YEAR}[a-z]?", s)]
        if rest:
            return rest[0], segments[0]
    only = segments[0]
    by = re.match(rf"^(.+?)\s+by\s+([A-Z][^,()]*?(?:\.[^,()]*?)*)(?:[,(]\s*{_YEAR}\)?)?$", only)
    if by and len(segments) == 1 and _looks_like_authors(by.group(2).rstrip(".")):
        return by.group(1), by.group(2)
    comma = re.match(rf"^(.*?),\s*{_YEAR}$", only)
    if comma:
        only = comma.group(1)
    return only, ""


def _is_imprint(segment: str) -> bool:
    """"Place: Publisher, year", as opposed to "Title: A Subtitle, year"."""
    m = re.match(rf"^{_PLACE}(.+)$", segment)
    if not m:
        return False
    if _PUBLISHER.search(m.group(1)):
        return True
    return bool(re.search(rf",\s*{_YEAR}\)?\.?$", segment)) and not re.match(r"(A|An) ", m.group(1))


def _person(name: str, alone: bool) -> bool:
    words = name.split()
    if not words or not _looks_like_authors(name) or re.fullmatch(r"(?:[A-Z]\.\s?)+", name):
        return False
    return alone or len(words) > 1


def _names_in(parts: list) -> list | None:
    """The comma-separated parts as a list of people, or None when they are not all names."""
    if len(parts) >= 2 and len(parts[0].split()) == 1 and re.fullmatch(r"(?:[A-Z]\.[\s-]?)+", parts[1]):
        parts = [f"{parts[0]}, {parts[1]}"] + parts[2:]
        first, rest = parts[:1], parts[1:]
    else:
        first, rest = [], parts
    names = [n.strip() for p in rest for n in re.split(r"(?:^|\s+)(?:and|&)\s+", p) if n.strip()]
    alone = not first and len(parts) == 1 and len(names) == 1
    if not all(_person(n, alone) or n.startswith("et al") for n in names):
        return None
    return first + names


def _comma_splits(head: str) -> list:
    """[(authors, title), ...] for "Names, Title", the likeliest first."""
    parts = head.split(", ")
    valid = {}
    for k in range(1, len(parts)):
        names, title = _names_in(parts[:k]), ", ".join(parts[k:])
        if names and not re.match(r"(and |& |(?:[A-Z]\.\s?)+(?:,|$))", title):
            valid[k] = (names, title)
    if not valid:
        return []
    best = end = min(valid)
    while end < len(parts) and re.match(r"(and |& |(?:[A-Z]\.\s?)+[A-Z][a-z])", parts[end]):
        end += 1  # keep taking "B. Smith" and "and C. Roe"
        best = end if end in valid else best
    return [valid[best]] + [valid[k] for k in sorted(valid) if k != best]


def _comma_form(body: str) -> list:
    """Splits for an entry that puts author and title in one comma-run before the imprint."""
    if re.search(r"[\u201c\"]", body):
        return []
    note = re.match(rf"^(.*?)\s*\([^()]*:[^()]*\b{_YEAR}\)", body)
    if note:
        return _comma_splits(note.group(1))
    segments = _sentences(body)
    while segments and re.fullmatch(rf"{_YEAR}[a-z]?", segments[-1]):
        segments.pop()
    if len(segments) == 2 and _is_imprint(segments[1]):
        return _comma_splits(segments[0])
    run = re.match(rf"^(.*?), {_PLACE}[^,:]+, {_YEAR}\.?$", body)
    if run and len(segments) == 1:
        return _comma_splits(run.group(1))
    return []


def _venue(body: str, title: str) -> str:
    """The journal named after an article title, or ""."""
    at = body.find(title)
    if not title or at < 0:
        return ""
    rest = body[at + len(title):].lstrip(" .,?!\"\u201d'\u2019)")
    rest = re.sub(rf"^\(?{_YEAR}\)?[.,]?\s*", "", rest)
    if re.match(r"(In |Translated|Edited)", rest):
        return ""
    m = re.match(r"([A-Z][^\d\"\u201c()]{2,120}?)(?=\.?\s*$|,?\s*(?:\d|vol\.|no\.|\()|\.\s)", rest)
    name = m.group(1).strip(" ,.:") if m else ""
    return "" if _is_imprint(rest) or ":" in name and _PUBLISHER.search(rest) else name


def _plain_reference(raw: str, previous: list) -> Reference | None:
    text = re.sub(r"\[([^\]]*)\]\((https?://[^)\s]+)\)", r"\1 \2", raw)  # markdown links
    text = text.replace("**", "").replace("__", "")
    text = re.sub(r"(?<!\w)[*_](?=\S)|(?<=\S)[*_](?!\w)", "", text)
    urls = [u.rstrip(".,;:)]>'") if "(" not in u else u.rstrip(".,;:>'") for u in _URL.findall(text)]
    doi, arxiv = _find_doi(text), _find_arxiv(text)
    if doi and re.match(r"(?i)10\.48550/arxiv\.", doi):
        arxiv = arxiv or doi.split(".", 2)[2]
    others = [u for u in urls if not re.search(r"(?i)doi\.org/|arxiv\.org/", u)]
    url = others[0] if others else None
    if url and url.lower().startswith("www."):
        url = "https://" + url
    body = _URL.sub(" ", text)
    body = re.sub(r"(?i)\b(?:arxiv\.org|doi\.org)/\S+", " ", body)
    body = re.sub(r"(?i)\[online\]\.?|\bavailable\s*:", " ", body)
    body = re.sub(r"(?i)\(\s*arxiv\s*:[^)]*\)|\[(?:preprint|cs\.\w+)\]", " ", body)
    body = re.sub(r"(?i)\(?\bdoi\b\s*:?\s*\(?10\.[^\s]+|\b10\.[\dxX]{4,9}/[^\s]+", " ", body)
    body = re.sub(r"(?i)\barxiv preprint\b|\barxiv\s*:\s*\S+(\s*\[[^\]]*\])?", " ", body)
    body = re.sub(r"(?i)[\(\[]?\b(accessed|retrieved|last (visited|accessed)|available (at|online))\b"
                  r"[^.;)\]]*(\d{4})?[^.;)\]]*[\)\]]?[.;:]?", " ", body)
    body = re.sub(r"<\s*>|\(\s*\)|\[\s*\]", " ", body)
    body = " ".join(body.split()).strip(" ,;:")
    body = re.sub(r"(?:\s+\.)+", ".", body)
    if re.fullmatch(r"(?i)(see|at|url|online|link|from|preprint|available)?[\s.:]*", body):
        body = ""

    same = _SAME_AUTHOR.match(body)
    if same:
        if not previous:
            return None
        body = body[same.end():]
    if same and body:  # the first part is the title: stand a placeholder where the author was
        core = re.sub(rf"\s*\([^()]*:[^()]*\b{_YEAR}\)", "", body)
        title, names = _fields("Same, A. " + core)
    else:
        title, names = _fields(body) if body else ("", "")
    title = _clean_title(title)
    if arxiv:
        title = re.sub(r"(?i)[.,]?\s+arxiv(\s+preprint)?$", "", title)
    authors, editors = _split_authors(names) if names else ([], False)
    splits = _comma_form(body) if body and not same else []
    if splits:
        authors, title = list(splits[0][0]), _clean_title(splits[0][1])
    if same:
        authors = list(previous)
    # "Author. Title, 2018." : the year may be the date of publication or part of the title
    dated = re.match(rf"^(.+), ({_YEAR})$", title)
    if dated and body.rstrip(".").endswith(title):
        title = dated.group(1)
    years = re.findall(rf"\b({_YEAR})[a-z]?\b", body.replace(title, " ", 1) if title else body)
    paren = re.search(rf"\(({_YEAR})[a-z]?[,)]", body)
    year = int(paren.group(1)) if paren else int(years[-1]) if years else None
    identified = bool(url or doi or arxiv)
    if body and title and not authors and not url and not re.search(r"[\u201c\"]", body):
        parts = _sentences(body)
        if (len(parts) > 1 and _clean_title(parts[0]) == title and not re.match(r"\(", parts[1])
                and not re.match(rf"(?:{_LOWER_VENUES})\b", parts[1])
                and not re.search(r"\d", parts[1]) and not _is_imprint(parts[1]) and not _PUBLISHER.search(parts[1])):
            return None
    if not title and not identified:
        return None
    if not identified and year is None and not authors:
        return None

    journal = re.search(r"\b(Journal|Proceedings|Review|Quarterly|Transactions|vol\.|no\.|pp\.)"
                        r"|\b(Advances in|Conference|NeurIPS|NIPS|ICLR|ICML|CVPR|EMNLP|eLife|bioRxiv|medRxiv|mBio|npj)\b"
                        r"|\. (Science|Nature)\b(?!:)"
                        r"|\b\d+\s*\(\d+(?:[-\u2013]\d+)?\)|\b\d+\s*:\s*\d+|, \d+, \d+[\u2013-]\d+"
                        r"|[.,] \d+ \(\d{4}\)", body.replace(title, " "))
    book = re.search(r"\b(Press|Publish\w*|Books|Verlag|Brill|Eerdmans|Routledge)\b"
                     r"|[.(] ?[A-Z][\w .]+(, [A-Z]{2})?: [A-Z]", body.replace(title, " "))
    if arxiv:
        kind = "preprint"
    elif url and _url_kind(url) != "web":
        kind = _url_kind(url)
    elif journal:
        kind = "article"
    elif book:
        kind = "book"
    elif url and not doi:
        kind = "web"
    else:
        kind = "unknown"
    venue = _venue(body, title) if kind == "article" else ""
    return Reference(raw, title, authors, year, doi, arxiv, url, kind, venue, editors)


MERGED = "this looks like more than one reference; put each on its own line"


class Unparsed(str):
    """An entry that was not read, with the reason when there is more to say than that."""

    def __new__(cls, text: str, reason: str = ""):
        entry = super().__new__(cls, text)
        entry.reason = reason
        return entry


def _works(entry: str) -> int:
    """How many different works the links and identifiers in an entry point to."""
    ids, links = set(), set()
    for match in _LINK.finditer(entry):
        token = match.group().rstrip(".,;:)]>")
        arxiv = re.search(r"(?i)(?:arxiv\s*:\s*|arxiv\.org/(?:abs|pdf|html)/|10\.48550/arxiv\.)"
                          r"([\dx]{4}\.[\dx]{4,5}|[a-z.-]+/\d{7})", token)
        doi = _find_doi(token)
        if arxiv:
            ids.add("arxiv " + arxiv.group(1).lower())
        elif doi:
            ids.add("doi " + doi.lower())
        else:
            links.add(re.sub(r"(?i)^(https?://)?(www\.)?", "", token).rstrip("/").lower())
    return len(ids) + len(links)


def _holds_two(entry: str) -> bool:
    """True when the text could hold a second reference, however the lines were split."""
    if _works(entry) > 1:
        return True
    entry = re.sub(r"(?i)\(\s*arxiv\s*:[^)]*\)", " ", entry)  # already counted by _works
    text = " ".join(_LINK.sub(" \u2042 ", entry).split())  # \u2042 marks where a link stood
    lead = re.search(r"(?i)(?<=[.;,)\]] )[\[(]?(reprinted in|reprint of|see also|accessed via|cf\.|quoted in|reviewed in|"
                     r"as cited in|cited in)\s+(.*)$", text)
    if lead and len(lead.group(2).split()) >= 3 and not re.match(
            r"(?i)(jstor|proquest|ebsco|project muse|google|hathi|internet archive|the \d{4}|\d{4})", lead.group(2)):
        return True
    text = re.sub(r"\b\d+\s+vols?\.", " ", text)
    text = re.sub(r"\((?:Original[^)]*|First published[^)]*)\)", " ", text)
    text = re.sub(r"(?i)\b(accessed|retrieved|reprinted?|first published)\b[^.\u2042]*\.?", " ", text)
    dated = re.findall(rf"\([^()]*\b{_YEAR}[a-z]?\b[^()]*\)|\(n\.\s?d\.\)", text)
    if len(dated) > 1:
        return True
    # "Author. (1978). Title ... Press, 1996": an APA date and, later, a second imprint date
    if re.search(rf"\({_YEAR}[a-z]?\)\..*\b(?:Press|Books)\b[^.()]*, {_YEAR}\b", text):
        return True
    # "Title (1999)" with no author is complete at the bracket
    titled = re.match(rf"^[^,()]+\({_YEAR}[a-z]?\)(?![.,:;])\s*(.+)$", text)
    if titled and ("\u2042" in titled.group(1) or len(_sentences(titled.group(1))) > 1):
        return True
    if re.search(r"(?<=\w\w[.?!] )[A-Z][\w'\u2019-]+, (?:[A-Z]\.\s?)+, [A-Z]", text):
        return True
    # what may follow once a reference is complete
    allowed = rf"(?:\s*(?:\u2042|[.,;:()\[\]<>]|\d+(?:[-\u2013]\d+)?\b|pp?\.|doi|URL|arXiv|(?:January|February|March|April|May|June|July|August|September|October|November|December)|bioRxiv|medRxiv|Preprint|\[Online\]|Available:|{_ADDED}[^.]*\.|\[[^\]]*\]))*\s*"
    ends = [r"\u2042", rf", {_YEAR}[a-z]?\)?\.",
            rf"\b(?!{_YEAR}\s*[-\u2013]\s*{_YEAR})\d+\s*[-\u2013]\s*\d+\)?\."]
    for end in ends:
        m = re.search(end, text)
        if m and not re.fullmatch(allowed, text[m.end():]):
            # a date in the middle of a sentence ("England, 1830.") is followed by the imprint
            rest = text[m.end():].strip(" .\u2042")
            if end == ends[1] and re.fullmatch(rf"(?:{_PLACE})?[^.]*\b(?:Press|Publish\w*|Books|Verlag)\b[^.]*", rest):
                continue
            if end == ends[2] and re.match(r"(In |Edited|Translated|[A-Z][\w ]*(Press|Books)\b)", rest):
                continue
            return True
    # nothing but the usual tail may follow the publisher
    for m in re.finditer(r"\b(?:Press|Publishers?|Publishing|Books|Verlag)\b[^.\u2042]*\.", text):
        if not re.fullmatch(allowed, text[m.end():]):
            return True
    # count the parts: author, title and venue; a fourth part is a second reference
    parts = [p for p in _sentences(re.sub(r"\u2042", " ", text))
             if not re.match(rf"(?:{_ADDED}|In |pp\.|Vol\.|\(|\[)|[\d\s,:()\u2013-]+$|{_YEAR}[a-z]?$", p)]
    apa = re.match(rf"^.*?\(({_YEAR}[a-z]?(?:,[^)]*)?|n\.\s?d\.)\)\.?", text)
    if apa:
        after = [p for p in _sentences(re.sub(r"\u2042", " ", text[apa.end():]))
                 if not re.match(rf"(?:{_ADDED}|In |pp\.|Vol\.|\(|\[)|[\d\s,:()\u2013-]+$", p)]
        return len(after) > 2
    if len(parts) > 3:
        return True
    # a new sentence that opens like a reference: "psf. requests", "bell hooks, ..."
    return bool(re.search(rf"(?<=[\w\])]{{2}}\. )(?!(?:{_LOWER_VENUES})\b)(?:[a-z][\w-]+\. |(?:bell|van|von|de|al-)[\w-]* [\w-]+[,.])", text))


def _parse_plain(text: str):
    refs, unparsed, previous = [], [], []
    for entry in _split_entries(text):
        if re.match(r"#{1,6}\s", entry):
            unparsed.append(Unparsed(entry, "a heading line that looks like a reference"))
            previous = []
            continue
        try:
            merged = _holds_two(entry)
            ref = None if merged else _plain_reference(entry, previous)
        except (ValueError, IndexError):
            merged, ref = False, None
        if ref is None and (_HAS_YEAR.search(entry) or _find_doi(entry) or _find_arxiv(entry)):
            year = re.search(rf"\b({_YEAR})[a-z]?\b", entry)
            refs.append(Reference(entry, "", [], int(year.group(1)) if year else None, _find_doi(entry),
                                  _find_arxiv(entry), None, "unread"))
            previous = []
        elif ref is None:
            unparsed.append(Unparsed(entry, MERGED if merged else ""))
            previous = []  # a following dash cannot be trusted to mean the entry before it
        else:
            refs.append(ref)
            previous = ref.authors
    return refs, unparsed


def parse_references(text: str):
    """(references, unparsed). Every input entry ends up in one of the two."""
    text = text.lstrip("\ufeff")
    if re.search(r"@\s*[A-Za-z]+\s*[{(][^\n]*?(,|=|\n)", text):
        return _parse_bibtex(text)
    return _parse_plain(text)


# ----------------------------------------------------------------- fetching

_INTERVALS = {"api.crossref.org": 1.1, "export.arxiv.org": 3.0, 
              "api.datacite.org": 0.2, "doi.org": 0.2}


def _public_address(address) -> bool:
    return (address.is_global and not address.is_multicast
            and address not in ipaddress.ip_network("64:ff9b::/96"))


def _public_url(url: str) -> bool:
    """Only http(s) to a public-looking host: a bibliography must not reach local services."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").rstrip(".").lower()
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not host or "@" in parts.netloc or "\\" in url:
        return False
    try:
        return _public_address(ipaddress.ip_address(host))
    except ValueError:
        return "." in host and not host.endswith((".local", ".internal", ".localhost", ".lan", ".home",
                                                  ".corp", ".home.arpa", ".localdomain")) \
            and not re.fullmatch(r"[\d.]+|0x[0-9a-f.]+", host)


_MAX_BODY, _TOTAL_TIME = 3_000_000, 30


def _resolves_publicly(url: str) -> bool:
    """With no proxy to do the lookup, check where the name really points."""
    parts = urllib.parse.urlsplit(url)
    if urllib.request.getproxies().get(parts.scheme):
        return True
    found = socket.getaddrinfo(parts.hostname, parts.port or 443, proto=socket.IPPROTO_TCP)
    return all(_public_address(ipaddress.ip_address(item[4][0].split("%")[0])) for item in found)


def _read(response, timeout: float) -> bytes:
    """The body, up to a size limit and within a total time, however slowly it arrives."""
    deadline = time.monotonic() + max(timeout, _TOTAL_TIME)
    chunks, size = [], 0
    reader = getattr(response, "read1", None) or response.read
    while size < _MAX_BODY:
        chunk = reader(min(65536, _MAX_BODY - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
        if time.monotonic() > deadline:
            raise OSError("the answer took too long")
    return b"".join(chunks)


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _public_url(newurl) or not _resolves_publicly(newurl):
            raise urllib.error.URLError("redirect to a non-public address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _transport(url: str, headers: dict, timeout: float):
    opener = urllib.request.build_opener(_SafeRedirect)
    request = urllib.request.Request(url, headers=headers)
    try:
        if not _resolves_publicly(url):
            raise OSError("the name points to a non-public address")
        with opener.open(request, timeout=timeout) as response:
            return response.status, _read(response, timeout), dict(response.headers)
    except urllib.error.HTTPError as error:
        return error.code, b"", dict(error.headers or {})


_CLOCK = threading.local()
_LOOKUP_LIMIT = 40  # seconds


class HttpFetcher:
    """fetch(url, accept=None) -> (status, body). Paced per host, with retries."""

    def __init__(self, transport=_transport, sleep=time.sleep, timeout=10, tries=3):
        self.transport, self.sleep, self.timeout, self.tries = transport, sleep, timeout, tries
        self._locks, self._last, self._failures, self._cache, self._resting = {}, {}, {}, {}, {}
        self._guard = threading.Lock()

    def __call__(self, url: str, accept: str | None = None):
        if (url, accept) in self._cache:
            return self._cache[(url, accept)]
        host = urllib.parse.urlsplit(url).hostname or ""
        if self._resting.get(host, 0) > time.monotonic():
            raise OSError("skipped after three connection failures; tried again after five minutes")
        with self._guard:
            lock = self._locks.setdefault(host, threading.Lock())
        headers = {"User-Agent": USER_AGENT, "Accept": accept or "*/*"}
        deadline = getattr(_CLOCK, "deadline", None)
        left = lambda: self.timeout if deadline is None else deadline - time.monotonic()
        queued = time.monotonic()
        lock.acquire()  # one request at a time per host
        if deadline is not None:  # time spent queueing behind other entries is not this lookup's
            deadline += time.monotonic() - queued
            _CLOCK.deadline = deadline
        try:
            status, body, problem = 0, b"", None
            tries = 1 if self._failures.get(host, 0) >= 3 else self.tries
            for attempt in range(tries):
                if attempt and left() < 2:
                    break
                if left() <= 0:
                    raise OSError(f"the {_LOOKUP_LIMIT} second limit for this lookup was reached")
                wait = self._last.get(host, 0) + _INTERVALS.get(host, 0.3) - time.monotonic()
                if wait > 0:
                    self.sleep(wait)
                reply_headers, problem = {}, None
                try:
                    status, body, reply_headers = self.transport(url, headers, max(1, min(self.timeout, left())))
                except (OSError, ValueError) as error:
                    problem = OSError(str(error))
                except Exception as error:  # http.client errors and the like
                    problem = OSError(f"{type(error).__name__}: {error}")
                self._last[host] = time.monotonic()
                if problem is None and status != 429 and status < 500 or problem is not None and attempt:
                    break  # a dead connection is tried twice, a busy answer three times
                if attempt + 1 < tries:
                    after = str(reply_headers.get("Retry-After", ""))
                    self.sleep(max(0, min(min(int(after), 20) if after.isdigit() else 2 ** (attempt + 1), left())))
            failed = problem is not None or status == 429 or status >= 500
            self._failures[host] = self._failures.get(host, 0) + 1 if failed else 0
            if problem is not None and self._failures[host] >= 3:
                self._resting[host] = time.monotonic() + 300
        finally:
            lock.release()
        if problem is not None:
            raise problem
        if status in (200, 404):
            self._cache[(url, accept)] = (status, body)
        return status, body


_SHARED: HttpFetcher | None = None


def default_fetch():
    global _SHARED
    if _SHARED is None:
        _SHARED = HttpFetcher()
    return _SHARED


# ----------------------------------------------------------------- records

class Unavailable(Exception):
    """A lookup that could not be completed."""


def _get(fetch, url: str, accept: str | None = None):
    """Body of a 200 answer, None for 404, else Unavailable."""
    try:
        status, body = fetch(url, accept)
    except Exception as error:
        raise Unavailable(str(error)[:120] or type(error).__name__) from None
    if status == 404:
        return None
    if status != 200:
        raise Unavailable(f"HTTP {status}")
    return body


def _json(fetch, url: str, accept: str | None = None):
    body = _get(fetch, url, accept)
    if body is None:
        return None
    try:
        data = json.loads(body)
    except ValueError:
        raise Unavailable("answer was not JSON") from None
    if not isinstance(data, dict):
        raise Unavailable("unexpected answer")
    return data


def _record(source: str, title: str, **more) -> dict:
    base = {"source": source, "title": " ".join(html.unescape(re.sub(r"<[^>]+>", "", title or "")).split()),
            "authors": [], "editors": [], "year": None, "venue": "", "doi": None, "url": None,
            "type": "", "digital": None, "arxiv": None, "alt_titles": [], "alt_names": [], "publishers": [], "venues": []}
    base.update(more)
    return base


def _crossref_record(item: dict) -> dict:
    def names(key):
        out = []
        for p in item.get(key) or []:
            full = " ".join(x for x in (p.get("given"), p.get("family")) if x) or p.get("name") or ""
            if full:
                out.append(full)
        return out
    title = (item.get("title") or [""])[0]
    subtitle = (item.get("subtitle") or [""])[0]
    if subtitle and norm(subtitle) not in norm(title):
        title = f"{title}: {subtitle}"
    year = None
    for key in ("published-print", "issued", "published", "published-online"):
        parts = (item.get(key) or {}).get("date-parts") or [[None]]
        if parts[0] and parts[0][0]:
            year = parts[0][0]
            break
    digital = None
    if any("creativecommons.org" in (l.get("URL") or "") for l in item.get("license") or []):
        links = item.get("link") or []
        digital = links[0].get("URL") if links else "https://doi.org/" + item.get("DOI", "")
    books, short = ([" ".join(html.unescape(re.sub(r"<[^>]+>", "", b)).split()) for b in
                     ([v] if isinstance(v, str) else v or []) if b]
                    for v in (item.get("container-title"),
                              item.get("short-container-title") or item.get("container-title-short")))
    return _record("Crossref", title, venues=list(dict.fromkeys(books + short)), authors=names("author"), editors=names("editor"), year=year,
                   venue=(books or [""])[0], doi=item.get("DOI"),
                   type=item.get("type") or "", digital=digital,
                   publishers=[item["publisher"]] if item.get("publisher") else [])


def _named_in(entry) -> list:
    """The books or proceedings an arXiv journal_ref or comment says the work is in, each phrase whole.

    A journal_ref is such a phrase. A comment holds one only after "published in", "accepted at" and the like.
    """
    said = {tag: " ".join(entry.findtext("{http://arxiv.org/schemas/atom}" + tag, "").split()).rstrip(" .")
            for tag in ("journal_ref", "comment")}
    names = [said["journal_ref"]] if said["journal_ref"] else []
    lead = re.search(r"(?i)(?:^|[.;,]\s+)(?:(?:published|accepted|presented|appear(?:s|ing|ed)?|to appear)"
                     r"(?:\s+as\s+an?\s+(?:\w+\s+)?paper)?\s+(?:in|at|to)|in:?)\s+([^;]+)", said["comment"])
    return names + ([lead.group(1).strip()] if lead else [])


def _arxiv_records(body: bytes) -> list:
    ns = {"a": "http://www.w3.org/2005/Atom"}
    if b"<!DOCTYPE" in body or b"<!ENTITY" in body:
        raise Unavailable("unexpected XML")
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise Unavailable("answer was not XML") from None
    if root.tag != "{http://www.w3.org/2005/Atom}feed":
        raise Unavailable("unexpected answer")
    records = []
    for entry in root.findall("a:entry", ns):
        ident = re.sub(r"^.*/abs/|v\d+$", "", entry.findtext("a:id", "", ns))
        title = entry.findtext("a:title", "", ns)
        authors = [a.findtext("a:name", "", ns) for a in entry.findall("a:author", ns)]
        if not authors or title.strip() == "Error":
            continue
        year = entry.findtext("a:published", "", ns)[:4]
        records.append(_record("arXiv", title, authors=authors, year=int(year) if year.isdigit() else None,
                               venue="arXiv", venues=_named_in(entry), arxiv=ident, type="preprint",
                               digital="https://arxiv.org/pdf/" + ident))
    return records


def _query(**params) -> str:
    return urllib.parse.urlencode(params, quote_via=urllib.parse.quote)


def _resolve_doi(fetch, doi: str):
    """A record, or None when the DOI does not exist. Unavailable when unknown."""
    quoted = urllib.parse.quote(doi, safe="/:;()._-")
    try:
        data = _json(fetch, "https://api.crossref.org/works/" + quoted)
        if data and data.get("message"):
            return _crossref_record(data["message"])
    except Unavailable:
        pass
    try:
        data = _json(fetch, "https://api.datacite.org/dois/" + quoted)
        if data:
            a = data["data"]["attributes"]
            titles = [t.get("title", "") for t in a.get("titles") or []]
            return _record("DataCite", titles[0] if titles else "", doi=doi, alt_titles=titles[1:],
                           authors=[c.get("name") or c.get("familyName") or "" for c in a.get("creators") or []],
                           year=a.get("publicationYear"),
                           venues=[t for t in [(a.get("container") or {}).get("title")] if t],
                           type=((a.get("types") or {}).get("resourceTypeGeneral") or "").lower())
    except (Unavailable, KeyError, TypeError):
        pass
    if _get(fetch, "https://doi.org/api/handles/" + quoted) is None:
        return None
    item = _json(fetch, "https://doi.org/" + quoted, "application/vnd.citationstyles.csl+json")
    if not item or not item.get("title"):
        raise Unavailable("the DOI is registered but its details could not be read")
    for key in ("title", "container-title", "subtitle"):
        if isinstance(item.get(key), str):
            item[key] = [item[key]]
    record = _crossref_record(item)
    record["source"] = "doi.org"
    return record


def _describe(record: dict) -> str:
    people = record.get("authors") or record.get("editors") or []
    who = ", ".join(people[:4]) + (" and others" if len(people) > 4 else "")
    out = f"\"{record['title']}\""
    if who:
        out += f" by {who}"
    if record.get("year"):
        out += f" ({record['year']})"
    if record.get("doi"):
        out += f", DOI {record['doi']}"
    elif record.get("arxiv"):
        out += f", arXiv:{record['arxiv']}"
    return out


# -------------------------------------------------------------------- pages

_WALL = re.compile(r"(?i)^(just a moment|attention required|access denied|are you a robot|verify|sign in|log ?in|"
                   r"before you continue|security check|client challenge|checking your browser|please wait|"
                   r"robot check|captcha|enable javascript|one moment|403 forbidden|error)\b")


def _page_titles(body: str):
    titles = []
    for m in re.finditer(r"(?is)<meta\b[^>]*>", body):
        attrs = {k.lower(): v1 or v2 for k, v1, v2 in re.findall(r"([\w:-]+)\s*=\s*(?:\"([^\"]*)\"|'([^']*)')", m.group())}
        if (attrs.get("property") or attrs.get("name") or "").lower() in ("og:title", "twitter:title", "citation_title", "dc.title"):
            titles.append(attrs.get("content", ""))
    for pattern in (r"(?is)<title\b[^>]*>(.*?)</title>", r"(?is)<h1\b[^>]*>(.*?)</h1>"):
        titles += re.findall(pattern, body)[:2]
    clean = [" ".join(html.unescape(re.sub(r"<[^>]+>", "", t)).split()) for t in titles]
    return [t for t in clean if t]


def _title_candidates(titles: list, url: str):
    out = []
    path = [p for p in urllib.parse.urlsplit(url).path.split("/") if p]
    for title in titles:
        out.append(title)
        pieces = re.split(r"\s+[|\u00b7\u2022\u2013\u2014:-]\s+", title)
        if len(pieces) > 1:  # drop a site name from either end
            out += [pieces[0], " - ".join(pieces[:-1]), " - ".join(pieces[1:])]
        if _url_kind(url) == "repository" and len(path) >= 2:
            stripped = re.sub(r"^(GitHub|GitLab) - ", "", title)
            if stripped.lower().startswith(f"{path[0]}/{path[1]}".lower()):
                description = stripped.split(": ", 1)[1] if ": " in stripped else ""
                description = re.sub(r"\s+[\u00b7|]\s+Git(Hub|Lab).*$", "", description)
                out += [path[1], f"{path[0]}/{path[1]}"]
                if description:
                    out += [description, f"{path[1]}: {description}"]
    return out


def _page_is(cited: str, candidate: str) -> bool:
    """A page title must match in full; only an extra bracket on the page's side is allowed."""
    return bool(cited) and (_same(_bare(cited), _bare(candidate))
                            or _same(_bare(cited), _bare(_TRAIL_PAREN.sub("", candidate.rstrip(".")))))


# ---------------------------------------------------------------------- lookup
#
# A reference passes only on its own proof: the record of its DOI or arXiv id, or
# the page it links to, confirms the title and every person it names. Nothing is
# accepted by searching a catalog for the title.

NEEDS_PROOF = "add a DOI, arXiv number, link or the file"
_TOKEN = re.compile(r"(?:[^\W_]|['\u2019\u2018\u02bc\u02bb`\u00b4\u02be\u02bf\u0300-\u036f])+")
_IDS = re.compile(r"(?i)\bpmid\s*:?\s*\d+|\bpmcid\s*:?\s*pmc\d+|\bisbn(?:-1[03])?\s*:?\s*[\d-]{9,}x?")
_ROMAN = {r: str(n) for n, r in enumerate(
    "i ii iii iv v vi vii viii ix x xi xii xiii xiv xv xvi xvii xviii xix xx".split(), 1)}
_SMALL = {"a", "an", "and", "the", "of", "in", "on"}
# words that are never read as a person's name
_BIB_WORDS = set("""
a an and the of in on for to et al by with from vol vols volume volumes no nos number issue part pp p page pages
ed eds edn edition editor editors edited rev revised reprint reprinted trans translated translation others jr sr iii
phd dissertation thesis arxiv preprint press publisher publishers publishing books verlag university
new york washington brill clark norton january february march april may june july august september october
november december
""".split())
# journal abbreviations that would otherwise look like a surname after initials ("Am J. Hum. Genet.")
_ABBREVIATIONS = set("am ann annu anthropol arch biol bull chem clin comp eur evol exp genet hum int mol nat natl "
                     "acad med phys proc res rev roy sci soc stud theol hist".split())
_NAME = r"[A-Z][a-z\u00c0-\u024f'\u2019-]+"
_NAMES_IN_PASSING = (
    rf"\bby\s+((?:(?:[A-Z]\.\s?)+|{_NAME}\s+){{1,3}}{_NAME})",   # by Jane Fake
    rf"(?<![\w.])(?:[A-Z]\.[\s-]?){{1,3}}\s?({_NAME})",           # J. Fake
    rf"\b({_NAME}),\s(?:[A-Z]\.\s?){{1,3}}(?![a-z])",             # Fake, J.
)
_EDITOR_CLAUSES = (
    r"\b[Ii]n:?\s[^()]*?\((?:[Ee]ds?\.?|[Ee]ditors?)\)",
    r"\b[Ii]n:?\s[^;()]*?,\s*editors?\b",
    r"(?:\b[Ee]dited by|\b[Ee]ds?\.)\s+(?:(?:[A-Z]\.\s?)+|[A-Z][a-z\u00c0-\u024f'\u2019-]+,?\s?|and\s|&\s)+",
)


def _tokens(text: str) -> list:
    """(folded word, start, end) for each word of the text."""
    return [(word, m.start(), m.end()) for m in _TOKEN.finditer(text) for word in norm(m.group()).split()]


def _words(text: str) -> list:
    return [w for w, _, _ in _tokens(text)]


def _cleaned(raw: str) -> str:
    """The entry without links and identifiers."""
    text = unicodedata.normalize("NFC", raw).replace("&", " and ").replace("**", "").replace("*", "")
    text = _LINK.sub(" . ", text)
    text = re.sub(r"(?i)\barxiv\s*:\s*\S+|\bdoi\s*:", " . ", text)
    return " ".join(_IDS.sub(" . ", text).split())


def _title_span(tokens: list, title: str):
    """(first, last) words of the longest place the title stands whole, or None."""
    words = [_ROMAN.get(w, w) for w in _bare(title).split()]
    seen = [_ROMAN.get(t[0], t[0]) for t in tokens]
    for i in range(len(seen)):
        a, b, skipped = i, 0, 0
        while words and a < len(seen) and b < len(words):
            if seen[a] == words[b]:
                a, b = a + 1, b + 1
            elif len(words) >= 4 and not skipped and b and words[b] in _SMALL:
                b, skipped = b + 1, 1
            elif len(words) >= 4 and not skipped and b and seen[a] in _SMALL:
                a, skipped = a + 1, 1
            else:
                break
        if words and b == len(words):
            return i, a - 1
    return None


def _person_parts(name: str):
    """(surname words, given words) of a record name."""
    family = _surname(name)[0]
    return family, [w for w in norm(_natural(name)).split() if w not in family]


def _explain_names(words: list, people: list):
    """Account for name words with record people. (people matched, variant used, words left).

    Each turn takes the person who accounts for the most words, so that of two people with one
    surname the one whose initials are written is the one matched.
    """
    left = list(words)
    matched, variant, waiting = [], False, list(people)
    surnames = {w for p in people for w in _person_parts(p)[0]}
    while waiting:
        best = None
        for number, person in enumerate(waiting):
            trial = _take_name(left, person, surnames)
            if trial and (best is None or len(trial[0]) < len(best[1][0])):
                best = number, trial
        if best is None:
            break
        matched.append(waiting.pop(best[0]))
        left, odd = best[1]
        variant = variant or odd
    return matched, variant, [w for w in left if w not in _PARTICLES]


def _take_name(words: list, person: str, surnames: set):
    """(words without this person's name, whether a variant was used), or None if not named."""
    left, variant = list(words), False
    family, given = _person_parts(person)
    if len(person.split()) == 1:
        family, given = [norm(person)], []
    forms = [family, norm(person.translate(_UMLAUTS)).split()[-len(family):]] if family else []
    parts = norm(person).split()  # a short name written family first: "Zong Li" for L. Zong
    if len(parts) == 2 and max(map(len, parts)) <= 4 and parts[0] in left:
        if parts[1][0] in left[max(left.index(parts[0]) - 1, 0):left.index(parts[0]) + 2]:
            forms.append([parts[0]])
            given = [parts[1]]
    if " of " in person:  # "Augustine of Hippo"
        forms.append(parts[:1])
    for form in forms:
        at = next((i for i in range(len(left)) if form and left[i:i + len(form)] == form), None)
        if at is not None:
            break
    else:
        return None
    del left[at:at + len(form)]
    unused = list(given)

    def fits(word):
        nonlocal variant
        if word in unused:
            unused.remove(word)
            return True
        if word in surnames:
            return False
        if unused and len(word) <= 3 and all(any(g.startswith(c) for g in unused) for c in word):
            for c in word:
                unused.remove(next((g for g in unused if g.startswith(c)), unused[0])) if unused else None
            return True
        for g in unused:
            if len(g) == 1 and len(word) > 1 and word[0] == g:
                unused.remove(g)
                return True
            if len(g) > 1 and len(word) > 2 and _variant(word, g):
                unused.remove(g)
                variant = True
                return True
        return False

    while at < len(left) and fits(left[at]):
        del left[at]
    while at > 0 and fits(left[at - 1]):
        del left[at - 1]
        at -= 1
    # a middle initial the record leaves out: "William M. Baker" for "William Baker"
    if len(given) == 1 and not unused and at + 1 == len(left) and len(left[at]) == 1:
        del left[at]
    return left, variant


_JOURNAL_TYPES = {"journal-article", "article-journal", "journalarticle"}  # Crossref, CSL, DataCite


def _abbreviates_journal(text: str, record: dict) -> bool:
    """Does the text open with the whole name of the record's journal, abbreviated?

    Each word must stand in order for a word of the name: in full, or cut short with a stop.
    """
    if record.get("type") not in _JOURNAL_TYPES:
        return False
    for venue in record.get("venues") or []:
        at = 0
        for word in (w for w in norm(venue).split() if w not in _SMALL and w != "for"):
            m = re.compile(r"[\s-]*([^\W\d_]+)(\.?)").match(text, at)
            if not m or not (norm(m[1]) == word or m[2] and word.startswith(norm(m[1]))):
                break
            at = m.end()
        else:
            if at and re.match(r"\s*(?:[,;:.(\[\d]|$)", text[at:]):
                return True
    return False


def _strangers(tail: str, record: dict, people: list) -> list:
    """Personal names written after the title that are not on the record."""
    out = []
    for pattern in _NAMES_IN_PASSING:
        for m in re.finditer(pattern, tail):
            # "J. Town Drain." where the journal stands, straight after the title, is not a person
            if not any(c.isalpha() for c in tail[:m.start()]) and _abbreviates_journal(tail[m.start():], record):
                continue
            words = _words(m.group(1))
            if words and not set(words) & (_BIB_WORDS | _ABBREVIATIONS) and _explain_names(words, people)[2]:
                out.append(m.group().strip(" .,"))
    return out


def _confirm(entry: str, record: dict) -> dict:
    """Does this record confirm the title and every person the entry names?"""
    text = _cleaned(entry)
    people = [a for a in record.get("authors") or record.get("editors") or [] if a]
    everyone = people + [e for e in record.get("editors") or [] if e]
    out = {"problems": [], "variant": False, "notes": [], "named": True}
    problems = out["problems"]
    titles = [record["title"]] + record.get("alt_titles", [])
    titles += [_TRAIL_PAREN.sub("", t) for t in titles]
    titles += [re.sub(r",\s*\d{3,4}\s*[-\u2013]\s*\d{2,4}$", "", t) for t in titles]
    titles += [_SUB_SPLIT.split(t, maxsplit=1)[0] for t in titles]  # a record subtitle may be left out
    tokens = _tokens(text)
    spans = [s for s in (_title_span(tokens, t) for t in titles) if s]
    if not spans:
        problems.append("the title is different")
        return out
    first, last = max(spans, key=lambda s: s[1] - s[0])
    if first and tokens[first - 1][0] in _ARTICLES and not text[tokens[first - 1][2]:tokens[first][1]].strip():
        first -= 1
    before, after = text[:tokens[first][1]].rstrip(), text[tokens[last][2]:]
    known = {w for t in [record["title"]] + record.get("alt_titles", []) for w in norm(t).split()}

    # ---- nothing may extend the title
    if before and not re.search(r"[.,;:)\]\"\u201c\u2018'\u00ab\u2014\u2013([]$", before):
        problems.append(f"words run into the title: \"{before[-40:]}\"")
    if after and not re.match(r"\s*([.,;:)(\[\]\"\u201d\u2019'\u00bb?!\u2014\u2013]|-\s|$)", after):
        problems.append(f"words run on from the title: \"{after.strip()[:40]}\"")
    for pattern in (r"[\"\u201d\u2019'\u00bb]?\s*(?::|\u2014|\s[\u2013-]\s|\u2013(?=\s))\s*([^.,;()\[\]\u201d\"]*)",
                    r"\W*(?:(?i:vol(?:ume)?|part|book)\.?\s+(?:\d+|[IVX]+|One|Two|Three)|[IVX]+)\b[.,:]?\s*"
                    r"((?:The|An?)\s+[^.,;()]+|[A-Z][a-z]+ [a-z][^.,;()]*)",
                    r"\.\s+((?:A|An)\s+[A-Z][^.,;()]*)\."):  # "Title. A Second Title." is a subtitle
        m = re.match(pattern, after)
        if m and [w for w in _words(m.group(1)) if not (w.isdigit() or w in _ROMAN or w in _BIB_WORDS or w in known)]:
            problems.append(f"the record does not have \"{m.group(1).strip()}\"")

    # ---- every person named: before the title, or right after it
    lead = [w for w in _words(before) if not w[0].isdigit() and w not in _BIB_WORDS]
    matched, out["variant"], left = _explain_names(lead, everyone)
    tail = after
    if not lead:  # "Title. Author and Author. Venue."
        for segment in re.split(r"(?<![A-Z])\.\s", after)[:3]:
            words = [w for w in _words(segment) if not w[0].isdigit() and w not in _BIB_WORDS | {"produced", "directed"}]
            got, variant, over = _explain_names(words, everyone)
            if got:
                matched, out["variant"], left, lead = got, variant, over, words
                tail = after.replace(segment, " . ", 1)
                break
    clauses = [m.group() for pattern in _EDITOR_CLAUSES for m in re.finditer(pattern, tail)]
    for clause in clauses:  # catalogs often leave editors out: a note, not a stop
        tail = tail.replace(clause, " . ")
    out["notes"] += [f"editors not checked: {c.strip(' .,')}" for c in clauses
                     if _explain_names([w for w in _words(c) if len(w) > 2 and w not in _BIB_WORDS], everyone)[2]]
    if not people:
        out["named"] = False
    elif left or _strangers(tail, record, everyone):
        extra_names = [" ".join(before[s:e] for w, s, e in _tokens(before) if w in left)] if left else []
        problems.append("not on the record: " + "; ".join(extra_names + _strangers(tail, record, everyone)))
    elif not matched:
        out["named"] = False
    if people and re.search(r"\bet\s+al\b|\band others\b", _cleaned(entry)) and matched:
        first_named = min(matched, key=lambda p: min((lead.index(w) for w in _person_parts(p)[0] if w in lead),
                                                     default=len(lead)))
        if len(people) < 2:
            problems.append("the entry says \"et al.\" but the record has one author")
        elif first_named != people[0]:
            problems.append(f"the first author is {people[0]}, not {first_named}")
    elif matched and len(people) > len(matched):
        out["notes"].append(f"the record has {len(people)} authors")
    extra = " ".join(after.split()).strip(" .,;:\"\u201d")
    if extra:
        out["notes"].append(f"not checked: {extra[:100]}")
    years = re.findall(rf"(?<![\d\u2013/-])({_YEAR})[a-z]?(?!\d)", before + " . " + after)
    if years and record.get("year") and int(years[0]) != record["year"]:
        out["notes"].append(f"cited year {years[0]}, record year {record['year']}")
    return out


def _as_entry(ref: Reference) -> tuple:
    """(the entry's own text, whether a note after it was set aside)."""
    if ref.raw.lstrip().startswith("@"):  # BibTeX: the parsed fields say what the entry names
        names = [a for a in ref.authors if not _ET_AL.match(a.strip())]
        more = ", et al." if len(names) < len(ref.authors) else "."
        return "; ".join(names) + f"{more} {ref.title}.", False
    own, *noted = re.split(r"\bNote:", ref.raw, maxsplit=1)  # an explanatory note may cite other works
    return own, bool(noted)


def _identifiers(ref: Reference, own: str) -> list:
    """The entry's own DOIs and arXiv ids, as ("DOI" or "arXiv id", value)."""
    ids = {}
    found = [(ref.doi, ref.arxiv_id)] + [(_find_doi(t), _find_arxiv(t)) for t in
                                         (m.group().rstrip(".,;:)]>*_") for m in _LINK.finditer(own))]
    for doi, arxiv in found:
        if doi and doi.lower().startswith("10.48550/arxiv."):
            arxiv, doi = doi.split(".", 2)[2], None
        if arxiv:
            ids["arXiv id", re.sub(r"v\d+$", "", arxiv)] = None
        if doi:
            ids["DOI", doi] = None
    return list(ids)


def _record_for(kind: str, value: str, fetch):
    """The record behind an identifier; None when it does not exist; Unavailable when unknown."""
    if kind == "DOI":
        return _resolve_doi(fetch, value)
    try:
        body = _get(fetch, "https://export.arxiv.org/api/query?" + _query(id_list=value))
        found = _arxiv_records(body) if body else []
        if found:
            return found[0]
    except Unavailable as error:
        if str(error) != "HTTP 400":  # 400 is arXiv's answer to an id that cannot exist
            return _resolve_doi(fetch, "10.48550/arXiv." + value)
    return _resolve_doi(fetch, "10.48550/arXiv." + value)


def _unproven(ref: Reference, note: str, tried=()) -> ReferenceResult:
    """Not checked, and a source file could settle it."""
    return ReferenceResult("not_checked", note, sources_tried=list(tried),
                           needs_file_proof={"title": ref.title, "authors": list(ref.authors)})


def _public_record(record: dict) -> dict:
    return {k: record.get(k) for k in ("source", "title", "authors", "year", "venue", "doi", "url", "arxiv")}


def _by_identifier(ref: Reference, own: str, ids: list, fetch) -> ReferenceResult:
    tried, good, gone, unread = [], [], [], []
    for kind, value in ids:
        try:
            record = _record_for(kind, value, fetch)
            tried.append(f"{kind}: answered")
        except Unavailable as error:
            tried.append(f"{kind}: failed ({error})")
            unread.append(f"the {kind} {value} could not be looked up ({error})")
            continue
        if record is None:
            gone.append(f"the {kind} {value} does not exist")
            continue
        seen = _confirm(own, record)
        if seen["problems"]:
            return ReferenceResult("found_wrong_details", f"{'; '.join(seen['problems'])}. The {kind} {value} is "
                                   f"{_describe(record)}", _public_record(record), None, tried)
        good.append((record, seen, value if kind == "arXiv id" else None))
    if gone:
        shown = f"; the rest matches {_describe(good[0][0])}" if good else ""
        return ReferenceResult("found_wrong_details", gone[0] + shown,
                               _public_record(good[0][0]) if good else None, None, tried)
    if unread:
        return ReferenceResult("not_checked", unread[0], sources_tried=tried)
    record, seen, arxiv = good[0]
    if not seen["named"]:
        return _unproven(ref, f"the entry and {_describe(record)} share no named author to confirm", tried)
    if seen["variant"]:
        return ReferenceResult("not_checked", f"a given name may be a nickname or another spelling; the record is "
                               f"{_describe(record)}", _public_record(record), None, tried)
    digital = "https://arxiv.org/pdf/" + arxiv if arxiv else record.get("digital")
    part = next((r for r, _, _ in good if r.get("type") in _PART_TYPES), record)
    # the part's own record goes last, so that its book stays the last title
    books = [b for r in sorted((r for r, _, _ in good), key=lambda r: r is part) for b in r.get("venues") or []]
    return ReferenceResult("found", f"the record of the entry's own identifier confirms it: {_describe(record)}",
                           dict(_public_record(record), venues=books, type=part.get("type"),
                                publishers=part.get("publishers") or [],
                                own_venues=part.get("venues") or []), digital, tried,
                           warnings=seen["notes"])


def _page_authors(page: str) -> list:
    """The people a page names as its authors, in its own metadata."""
    names = []
    for m in re.finditer(r"(?is)<meta\b[^>]*>", page):
        attrs = {k.lower(): a or b for k, a, b in re.findall(r"([\w:-]+)\s*=\s*(?:\"([^\"]*)\"|'([^']*)')", m.group())}
        key = (attrs.get("name") or attrs.get("property") or "").lower()
        if key in ("citation_author", "author", "dc.creator", "article:author", "parsely-author"):
            names.append(attrs.get("content", ""))
    for block in re.findall(r"(?is)<script[^>]*ld\+json[^>]*>(.*?)</script>", page):
        for author in re.findall(r"\"author\"\s*:\s*(\[[^\]]*\]|\{[^}]*\})", block):
            names += re.findall(r"\"name\"\s*:\s*\"([^\"]+)\"", author)
    names = [" ".join(html.unescape(n).split()) for n in names]
    return list(dict.fromkeys(n for n in names if n and not n.startswith("http")))


class _HeadMeta(HTMLParser):
    """The meta tags of a page's head. Only a head that ends "closed" can be trusted."""

    def __init__(self):
        super().__init__()
        self.metas, self.at, self.skip, self.depth = [], "before", "", 0

    def handle_starttag(self, tag, attrs):
        if self.skip:
            self.depth += tag == self.skip
        elif self.at == "before" and tag in ("html", "head"):
            self.at = "head" if tag == "head" else "before"
        elif self.at == "before":
            self.at = "bad"
        elif self.at == "head":
            if tag in ("script", "style", "title", "noscript", "noframes", "template"):
                self.skip, self.depth = tag, 1
            elif tag == "meta":
                if len(attrs) != len(dict(attrs)):
                    self.at = "bad"
                self.metas.append(dict(attrs))
            elif tag not in ("base", "link"):
                self.at = "bad"

    handle_startendtag = handle_starttag  # "<script />" still opens a script

    def handle_endtag(self, tag):
        if self.skip:
            self.depth -= tag == self.skip
            if not self.depth:
                self.skip = ""
        elif self.at == "head" and tag in ("head", "body", "html", "br"):
            self.at = "closed" if tag == "head" else "bad"

    def handle_data(self, data):
        if not self.skip and self.at in ("before", "head") and data.strip():
            self.at = "bad"


def _publication_date(value: str) -> tuple:
    """The printed parts of a real date, without inventing a missing month or day."""
    match = re.fullmatch(rf"({_YEAR})(?:([-/])([0-9]{{1,2}})(?:\2([0-9]{{1,2}}))?)?", value)
    if not match:
        return ()
    year, _, month, day = match.groups()
    try:
        date(int(year), int(month or 1), int(day or 1))
    except ValueError:
        return ()
    return tuple(int(part) for part in (year, month, day) if part)


def _head_details(ref: Reference, tags: dict, venue: str) -> bool:
    """Check the original fields before granting a venue match. The general parser
    needs only a year and one container, which can hide contradictory details here.
    """
    dates = [_publication_date(tags[key]) for key in ("citation_publication_date", "citation_date",
                                                      "citation_year") if key in tags]
    if not ref.year or not dates or tags.get("citation_year", str(ref.year)) != str(ref.year):
        return False
    published = max(dates, key=len)
    raw = ref.raw.strip()
    if raw.startswith("@"):
        start = re.match(r"@\s*[A-Za-z]+\s*[{(]", raw)
        fields = _bib_fields(raw[start.end():-1], {}) if start else None
        supported = {"title", "subtitle", "author", "editor", "url", "year", "date", "note",
                     "journal", "booktitle", "volume", "number", "issue", "pages"}
        if not fields or set(fields) - supported or fields.get("year", "").strip() != str(ref.year):
            return False
        if any(norm(_delatex(fields[k])) != norm(venue) for k in ("booktitle", "journal") if k in fields):
            return False
        if "date" in fields:
            dates.append(_publication_date(fields["date"].strip()))
        if "note" in fields:
            # Paper Trail prints a conference event and the issue date in a note.
            note = re.fullmatch(r"(?:(.+), )?issued (.+)", _delatex(fields["note"]))
            if not note:
                return False
            event = note.group(1)
            if event and (not norm(event).startswith(norm(venue) + " ") or
                          set(re.findall(r"\b[0-9]{4,}\b", event)) != {str(ref.year)}):
                return False
            dates.append(_publication_date(note.group(2)))
        for key, tag in (("volume", "citation_volume"), ("number", "citation_issue"), ("issue", "citation_issue")):
            if key in fields and (not re.fullmatch(r"[0-9]+", fields[key]) or fields[key] != tags.get(tag)):
                return False
        if "pages" in fields:
            pages = re.fullmatch(r"([0-9]{1,9})\s*[-–]\s*([0-9]{1,9})", _delatex(fields["pages"]))
            if not pages or pages.groups() != (tags.get("citation_firstpage"), tags.get("citation_lastpage")):
                return False
            if int(pages[1]) > int(pages[2]):
                return False
    else:
        # A plain entry can also supply more than one year. Do not pick a convenient one.
        text = _URL.sub(" ", raw).replace(ref.title, " ", 1)
        if re.findall(r"\b[0-9]{4,}\b", text) != [str(ref.year)]:
            return False
    return all(parts and parts[0] == ref.year and parts == published[:len(parts)] for parts in dates)


def _head_name(cited: str, author: str) -> bool:
    """Allow a cited initial, never two different given names with that initial."""
    def words(name):
        return norm(" ".join(reversed(name.split(",", 1)))).split()

    left, right = words(cited), words(author)
    return (_name_in(cited, author) and len(left) == len(right) and
            all(a == b or (len(a) == 1 and b.startswith(a)) for a, b in zip(left, right)))


def _head_venue(page: str, ref: Reference) -> str:
    """The venue in the head's citation tags, when they plainly describe the cited work and year; else ""."""
    head = _HeadMeta()
    try:
        head.feed(page.lstrip("\ufeff"))
        head.close()
    except Exception:  # the parser can fail on a broken declaration
        return ""
    if head.at != "closed":
        return ""
    tags, authors = {}, []
    for attrs in head.metas:
        key = (attrs.get("name") or "").strip().lower()
        value = " ".join((attrs.get("content") or "").split())
        if key == "citation_author":
            authors.append(value)
        elif key.startswith("citation_"):
            if key in tags or not value:
                return ""
            tags[key] = value
    venues = [tags[k] for k in ("citation_journal_title", "citation_conference_title") if k in tags]
    title = norm(tags.get("citation_title", ""))
    if len({norm(v) for v in venues}) != 1 or not any(c.isalpha() for c in norm(venues[0])):
        return ""
    if not any(c.isalpha() for c in title) or title != norm(ref.title) or not _head_details(ref, tags, venues[0]):
        return ""
    names = _cited_names(ref)
    if not names or not all(authors) or len(set(map(norm, authors))) != len(authors):
        return ""
    if len(names) < len(ref.authors):
        if len(authors) <= len(names):
            return ""
    elif len(names) != len(authors):
        return ""
    if any(not _head_name(n, a) for n, a in zip(names, authors)):
        return ""
    return venues[0]


def _authorless(ref: Reference, note: str, tried: list) -> ReferenceResult:
    """The entry names no author and its link works: its file and both reviewers settle it."""
    result = _unproven(ref, note, tried)
    result.no_author = not _cited_names(ref)
    return result


def _by_page(ref: Reference, fetch) -> ReferenceResult:
    url, kind, tried = ref.url, _url_kind(ref.url), []
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    if not _public_url(url):
        return _unproven(ref, "the address is not a public web address, so it was not opened")
    if parts.path in ("", "/") and not parts.query:
        return _unproven(ref, "a home page confirms nothing; " + NEEDS_PROOF)
    oembed = None
    if kind == "video":
        base = ("https://vimeo.com/api/oembed.json?" if "vimeo" in host
                else "https://www.youtube.com/oembed?format=json&")
        oembed = base + "url=" + urllib.parse.quote(url, safe="")
    try:
        status, body = fetch(oembed or url, None)
    except Exception as error:
        return _unproven(ref, f"the page could not be opened ({str(error)[:100]})", [f"{host}: failed"])
    tried.append(f"{host}: HTTP {status}")

    def wrong(note, record=None):
        return ReferenceResult("found_wrong_details", note, record, None, tried)

    if status in (404, 410) or (oembed and status == 400):
        return wrong("nothing exists at that address")
    if status != 200:
        return _unproven(ref, f"the page could not be read (HTTP {status})", tried)
    if body[:5] == b"%PDF-":
        return _authorless(ref, "the page is a PDF, which is not read here", tried)
    if oembed:
        try:
            data = json.loads(body)
            titles, authors = [data["title"]], [data.get("author_name") or ""]
        except (ValueError, KeyError, TypeError):
            return _unproven(ref, "the video details could not be read", tried)
    else:
        page = body.decode("utf-8", "replace")
        titles, authors = _page_titles(page), _page_authors(page)
    if not titles or _WALL.search(titles[0]):
        return _unproven(ref, "the site showed no readable page", tried)
    record = {"source": "video site" if oembed else "web page", "title": titles[0],
              "authors": [a for a in authors if a], "url": url}
    if not ref.title:
        return _unproven(ref, "no title could be read from the entry", tried)
    if not any(_page_is(ref.title, t) for t in _title_candidates(titles, url)):
        return wrong(f"the page at that address is titled \"{titles[0]}\", not the cited title", record)
    names = _cited_names(ref)
    if not names:
        entry = f" {norm(_URL.sub(' ', ref.raw))} "
        left_out = [a for a in record["authors"] if f" {norm(a)} " not in entry]
        if left_out:
            return _unproven(ref, f"the entry names no author, but the page names {', '.join(left_out[:4])}; "
                             "add the author to the entry", tried)
        return _authorless(ref, "the page title matches; the entry names no author to confirm", tried)
    if not record["authors"]:
        return _unproven(ref, "the page title matches, but the page names no author to confirm", tried)
    missing = _missing_names(ref, record)
    if oembed:  # a channel name often holds more than the person's name
        missing = [a for a in names if not _name_in(a, record["authors"][0])]
    if not missing and not oembed and _variant_names(ref, record):
        return _unproven(ref, f"a given name may be a nickname or another spelling: "
                         f"{', '.join(_variant_names(ref, record))}", tried)
    if missing:
        return wrong(f"{', '.join(missing)} is not named as an author by the page, which names "
                     f"{', '.join(record['authors'][:4])}", record)
    if len(names) < len(ref.authors) and (len(record["authors"]) < 2 or not _name_in(names[0], record["authors"][0])):
        return wrong(f"the page does not name {names[0]} first of several authors, as \"et al.\" says", record)
    # head metadata may only clear a venue hold, and only with the venue's name exactly as printed
    claimed = "" if oembed else _unnamed_container(ref, record)
    venue = _head_venue(page, ref) if claimed else ""
    if venue and norm(venue) == norm(claimed):
        record.update(venues=[venue], year=ref.year)
    return ReferenceResult("found", "the linked page confirms the title and authors", record,
                           None if oembed else url, tried)


def _after_title(ref: Reference, record_title: str) -> str:
    """What the entry says after the work's own title: "in" inside the title names no book."""
    text = _cleaned(_as_entry(ref)[0])
    tokens = _tokens(text)
    # the record's title first: the title read from the entry may have swallowed the venue
    for title in (record_title, ref.title):
        titles = [title, _SUB_SPLIT.split(title, maxsplit=1)[0]] if title else []
        spans = [x for x in (_title_span(tokens, t) for t in titles) if x]
        if spans:
            break
    return text[tokens[max(spans, key=lambda x: x[1] - x[0])[1]][2]:] if spans else text


# record types that say the work is part of a book or proceedings (Crossref, CSL, DataCite)
_PART_TYPES = {"book-chapter", "book-section", "book-part", "book-track", "proceedings-article", "reference-entry",
               "chapter", "paper-conference", "entry", "entry-dictionary", "entry-encyclopedia",
               "bookchapter", "conferencepaper"}
# a person as an editor list writes one: initials and a surname in either order, or given and family name
_PERSON = (r"(?:(?:[A-Z]\.[\s-]?)+\s*(?:(?:van|von|de|der)\s+)?[A-Z][\w'\u2019-]+|[A-Z][\w'\u2019-]+,\s*(?:[A-Z]\.[\s-]?)+"
           r"|[A-Z][\w'\u2019-]+(?:\s+[A-Z]\.)*\s+[A-Z][\w'\u2019-]+)")
_PEOPLE = rf"{_PERSON}(?:\s*(?:,|;|\band\b)\s*(?:and\s+)?{_PERSON})*(?:,?\s*(?:et al\.?|and others))?"

# volume, issue, page, edition and access words: beside a venue's name, not part of it
_SET_ASIDE = set("""vol volume no issue pp p art article ed eds edn edition epub doi url online available at accessed
retrieved from january february march april may june july august september october november december
jan feb mar apr jun jul aug sep sept oct nov dec""".split())
# words that may follow a publisher's own name
_HOUSE = "press|publishers?|publishing|books|inc|ltd|llc|bv|co|group|media|science|business|international|us|and"


def _book_key(title: str) -> str:
    """Keep numbers in a venue's name: two meetings can differ only in their year."""
    words = [w for w in norm(title).split() if w not in _SET_ASIDE]
    return " ".join(words[1:] if words[:1] == ["the"] else words)


_LOCATOR = r"\s*[a-z]?\d+(?:\([\d\u2013-]+\))?(?:\s*[-\u2013:]\s*[a-z]?\d+)*(?=\s*[,.;)]|\s*$)"


def _without_locators(text: str) -> str:
    """Remove labelled locators before comparing: 'vol. 12' cannot prove 'Meeting 12'."""
    return re.sub(r"(?i)\b(?:vol(?:ume)?|issue|no|pp?|art(?:icle)?)\b\.?" + _LOCATOR, " ", text)


def _arxiv_journal(ref: Reference) -> bool:
    """BibTeX with an arXiv id keeps only an explicit journal in venue."""
    return bool(ref.arxiv_id and ref.venue and ref.raw.lstrip().startswith("@"))


def _unnamed_container(ref: Reference, record: dict) -> str:
    """The venue words the entry prints, when they are not plainly the record's names; else ""."""
    venues = record.get("venues") or []
    if _arxiv_journal(ref):
        # A separate journal field is a whole name. Neither another field nor a
        # second identifier may fill in missing words or hide a conflicting name.
        claims = list(dict.fromkeys(x for x in (ref.venue, ref.host, ref.series) if x))
        name = norm(ref.venue)
        if name and venues and all(norm(v) == name for v in claims + venues):
            return ""
        return " . ".join(claims)
    if record.get("source") == "arXiv":
        # A journal_ref can append pages and publication date to the name.
        venues = [re.sub(r"(?i)[,;]" + _LOCATOR, " ", _without_locators(b)) for b in venues]
    names = sorted({_book_key(b) for b in venues} - {""}, key=len, reverse=True)
    bibtex = ref.raw.lstrip().startswith("@")
    numbers = {w for name in names for w in name.split() if re.fullmatch(r"[a-z]?\d+", w)}
    check_numbers = record.get("type") in _PART_TYPES or bool(numbers)
    if bibtex:
        journal = ref.venue if re.search(r"(?i)\bjournal\s*=", ref.raw) else ""
        said = text = " . ".join(x for x in (ref.host or journal, ref.series) if x)
    else:
        said = re.sub(r"^[\W_]+", "", _after_title(ref, record.get("title") or "")).rstrip(" .")
        said, led = re.subn(r"(?i)^in\b:?\s*", "", said)
        if not names and not led and not check_numbers:
            return ""
        # editors and the publisher are not venue words
        text = re.sub(rf"(?:\b[Ee]dited by|\b[Ee]ds?\.(?=\s+[A-Z]))\s*{_PEOPLE}|{_PEOPLE}\s*,?\s*"
                      r"\((?:[Ee]ds?|[Ee]ditors?)\.?\)", " ", said)
        text = re.sub(r"(?i)\b\d+(?:st|nd|rd|th)\s+(?:ed|edn|edition)\b", " ", text)
        for publisher in record.get("publishers") or []:
            first = re.sub(r"^the ", "", norm(publisher)).split()[:1]
            if first and not any(first[0] in name.split() for name in names):
                text = re.sub(rf"(?i)\b{first[0]}\b(?:[\s,]+(?:{_HOUSE})\b)*", " ", text)
        if not led and all(w in _BIB_WORDS or re.fullmatch(r"[a-z]?\d+", w) for w in _book_key(text).split()):
            return ""
        if check_numbers:
            text = _without_locators(text)
    forms = {_book_key(text)}
    if not bibtex and check_numbers:
        # A bare number after a comma may belong to the meeting. Only set it
        # aside when the remaining name still accounts for the catalog numbers.
        shortened = _book_key(re.sub(r"(?i)[,;]" + _LOCATOR, " ", text))
        if numbers and (shortened not in names or not numbers.issubset(shortened.split())):
            # Unlabelled page range, volume(issue) or electronic article number.
            marked = r"(?i)[,;](?=\s*(?:[a-z]?\d+\s*[-\u2013(]|e\d+\b))" + _LOCATOR
            shortened = _book_key(re.sub(marked, " ", text))
        forms.add(shortened)
    for heard in forms:
        for name in names:
            heard = re.sub(rf"(?<!\S)(?:the )?{re.escape(name)}(?!\S)", " ", heard)
        if not bibtex and not check_numbers:
            # Journal citations also use unlabelled numbers directly after the name.
            heard = re.sub(r"(?<!\S)[a-z]?\d+(?!\S)", " ", heard)
        if not heard.strip():
            return ""
    return said


def _without_title_metadata(said: str, title: str) -> str:
    """Drop bracketed notes that name no venue: the title's own initials, and plain words in a version or date note."""
    short = re.match(r"[\s.,:;]*\(\s*([A-Z]{2,})\s*\)", said)
    if short:
        words = [w for w in norm(title).split() if w not in {"a", "an", "and", "at", "for", "in", "of", "on", "the", "to", "with"}]
        if short[1].lower() in "".join(w[0] for w in words):
            said = said[short.end():]

    def note(group):
        # a venue's name carries a capital; "later revised" and the like do not
        return re.sub(r"[^\W\d_]+", lambda w: " " if w[0].islower() else w[0], group[0])

    dated = (r"\(\s*(?:v\d+\b|[Vv]ersion\b|(?:19|20)\d\d\b|(?:\d{1,2}\s+)?(?:January|February|March|April|May|June|July"
             r"|August|September|October|November|December)\b)[^()]*\)")
    return re.sub(dated, note, said)


def venue_unread(ref: Reference, record: dict) -> bool:
    """The entry prints words after the title that may name a venue, and its preprint record names none.

    The record cannot confirm them, so a source file that is silent about them leaves the entry not checked.
    """
    if not ref.arxiv_id or record.get("venues") or ref.raw.lstrip().startswith("@"):
        return False                                 # a BibTeX venue field is already held above
    title = record.get("title") or ref.title or ""
    said = _LINK.sub(" ", _after_title(ref, title))
    said = _without_title_metadata(said, title)
    said = re.sub(r"(?i)\[[^\]]*\]|\bcorr\b|\babs/\S+|\be-?prints?\b", " ", said)
    return any(len(w) > 1 and w.isalpha() and w not in _BIB_WORDS and w not in _SET_ASIDE for w in norm(said).split())


def _host_confirmed(ref: Reference, result: ReferenceResult) -> ReferenceResult:
    """An entry that prints a venue passes only when the record words its name the same way."""
    if result.status != "found":
        return result
    record = result.record or {}
    claimed = _unnamed_container(ref, record)
    if not claimed:
        return result
    kind, books = record.get("type"), record.get("venues") or []
    named = ", ".join(f"\"{b}\"" for b in books[:3])
    held = _unproven(ref, f"the record does not show that this is in \"{claimed[:80]}\""
                     + (f" as worded; it names {named}" if named else ""), result.sources_tried)
    held.record = result.record
    # a record that names its book leaves nothing for a file to settle, only whether two names are one
    if record.get("own_venues") or (_arxiv_journal(ref) and books):
        held.needs_file_proof = None
        # a cited year that the record writes in the venue's own name is not a wrong year
        years = [w.split()[2].rstrip(",") for w in result.warnings if w.startswith("cited year")]
        if all(any(year in b for b in books) for year in years):
            held.book_name = {"entry": claimed, "record": "; ".join(books)}
    return held


def _one_version(ref: Reference, result: ReferenceResult) -> ReferenceResult:
    """Contradictory versions are wrong details, whatever else the lookup showed."""
    note = _version_conflict(ref)
    if not note:
        return result
    if result.status == "found_wrong_details":
        note = f"{note}. Also: {result.note}"
    return ReferenceResult("found_wrong_details", note, result.record, None, result.sources_tried,
                           warnings=result.warnings)


def check_reference(ref: Reference, fetch=None) -> ReferenceResult:
    """Check one reference. `fetch(url, accept=None) -> (status, body)` is injectable."""
    fetch = fetch or default_fetch()
    own, noted = _as_entry(ref)
    ids = _identifiers(ref, own)
    before = getattr(_CLOCK, "deadline", None)
    _CLOCK.deadline = time.monotonic() + _LOOKUP_LIMIT
    try:
        if ref.raw.lstrip().startswith("@") and not ref.title:
            result = _unproven(ref, "no title could be read from the entry")
        elif ids:
            result = _by_identifier(ref, own, ids, fetch)
        elif ref.url:
            result = _by_page(ref, fetch)
            if not _cited_names(ref) and not result.no_author:
                result.needs_file_proof = None      # with no author to look for, a file alone proves too little
        else:
            result = _unproven(ref, NEEDS_PROOF)
    finally:
        _CLOCK.deadline = before
    if noted and result.status == "found":
        result.warnings.append("the note after the reference was not checked")
    return _one_version(ref, _host_confirmed(ref, result))


def check_references(refs: list, fetch=None, workers: int = 4) -> list:
    fetch = fetch or default_fetch()

    def one(ref):
        try:
            return check_reference(ref, fetch=fetch)
        except Exception as error:  # a fault in one entry must not pass or hide the others
            return ReferenceResult("not_checked", f"the check failed: {type(error).__name__}: {error}")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, refs))


# ---------------------------------------------------------------------- CLI

def _clean(text) -> str:
    """One line, with no control or direction characters: nothing from outside can forge output."""
    text = "".join(" " if c.isspace() else c for c in str(text))
    return "".join(c for c in text if unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Co"))


def _clean_all(value):
    if isinstance(value, str):
        return _clean(value)
    if isinstance(value, dict):
        return {k: _clean_all(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean_all(v) for v in value]
    return value


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="run.py refs",
                                     description="Check each entry of a bibliography against its own DOI, arXiv id or link.")
    parser.add_argument("--file", required=True, help="bibliography: .bib, .txt or .md")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)
    path = Path(args.file)

    def bad(message):
        print(f"refs: {message}", file=sys.stderr)
        return 2

    if path.suffix.lower() not in (".bib", ".txt", ".md"):
        return bad("give a .bib, .txt or .md file; save other formats as plain text first")
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except OSError as error:
        return bad(f"cannot read {path.name}: {error.strerror}")
    except UnicodeDecodeError:
        return bad(f"{path.name} is not UTF-8 text; save it as UTF-8 and try again")
    refs, unparsed = parse_references(text)
    if not refs and not unparsed:
        return bad(f"no references found in {path.name}")
    results = check_references(refs, fetch=default_fetch())
    counts = {"entries": len(refs) + len(unparsed), **{s: 0 for s in STATUSES}, "unparsed": len(unparsed)}
    for result in results:
        counts[result.status] += 1
    if args.json:
        print(json.dumps(_clean_all({"counts": counts, "unparsed": unparsed,
                          "unparsed_reasons": [getattr(u, "reason", "") for u in unparsed],
                          "results": [{**asdict(r), **asdict(x)} for r, x in zip(refs, results)]}),
                         ensure_ascii=False, indent=2))
    else:
        for index, (ref, result) in enumerate(zip(refs, results), 1):
            print(f"{index}. {result.status.upper().replace('_', ' ')}: "
                  f"{_clean(ref.title or ref.url or ref.doi or ref.arxiv_id)}")
            print(f"   {_clean(result.note)}")
            for warning in result.warnings:
                print(f"   warning: {_clean(warning)}")
            if result.status == "found":
                print(f"   read at: {_clean(result.digital_url or 'no digital text located')}")
        for entry in unparsed:
            reason = getattr(entry, "reason", "") or "could not be read as a reference"
            print(f"NOT CHECKED ({reason}): {_clean(entry)}")
        print(", ".join(f"{k.replace('_', ' ')}: {v}" for k, v in counts.items()))
    return 0 if counts["found"] == counts["entries"] else 1
