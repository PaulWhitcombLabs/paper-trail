# Adapted from scripts/check-quotes.py in leiverkus/research-superpowers v0.50.1,
# Copyright (c) 2026 Patrick Leiverkus, MIT License (see THIRD-PARTY.md).
# Kept: normalisation, ellipsis fragments, running-head removal, near-match
# diagnosis, MIN_WORDS. Changed: matching is on whole words, not a letter stream,
# and no difference in wording is written off as extraction noise.
"""Does a quote stand, word for word, in a source's pages?"""

import bisect
import difflib
import math
import re
import unicodedata
from collections import Counter

MIN_WORDS = 5          # shorter quotes are terms, and would match anywhere
MIN_FRAGMENT = 2       # words each side of a cut needs, or anything can be stitched
CUT_REACH = 600        # words a marked cut may leave out
NEAR = 0.6             # share of the quote's words in order: at least this is "altered"

NEGATIONS = {"not", "no", "never", "nor", "none", "neither", "without", "cannot", "t",
             "hardly", "nicht", "kein", "keine", "nie", "ohne", "ne", "pas", "non", "sans",
             "nec", "neque", "haud", "οὐ", "οὐκ", "οὐχ", "μή", "μὴ"}

# Words whose loss under a cut widens or reverses a claim.
LIMITING = {"only", "merely", "just", "except", "unless", "until", "if", "hardly", "scarcely",
            "barely", "rarely", "seldom", "few", "little", "some", "sometimes", "partly",
            "partially", "mostly", "almost", "nearly", "may", "might", "perhaps", "possibly",
            "probably", "apparently", "allegedly", "reportedly", "supposedly",
            "nur", "kaum", "vielleicht", "seulement", "vix", "nisi", "tantum", "μόνον"}

# Words that turn what follows them around, just before a quote starts.
BEFORE_NEGATIONS = NEGATIONS | {"hardly"}
NEGATING_VERBS = {"refuse", "refused", "refuses", "fail", "failed", "fails"}    # ... "to"

# Scripts written without spaces (Thai, Lao, Burmese, Khmer, Japanese, Chinese):
# each character is matched as a word of its own, vowel and tone marks included.
_UNSPACED = ("\u0e01-\u0e3a\u0e40-\u0e4e\u0e81-\u0edf\u1000-\u103f\u1780-\u17d3\u3005\u3007"
             "\u3041-\u309f\u30a1-\u30fa\u30fc-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
             "\U00020000-\U0003ffff")
_IS_UNSPACED = re.compile(f"[{_UNSPACED}]")
_LETTER = rf"(?:(?![{_UNSPACED}])[^\W_])"

_OPTIONAL = "\x02"     # marks a footnote number that a quote may leave out
_WORD = re.compile(rf"\x02\d+|\d+(?:[.,]\d+)+{_LETTER}*|[{_UNSPACED}]|"
                   rf"{_LETTER}(?:{_LETTER}|[\u0300-\u036f])*|[%$£€¥<>=±+]|(?<!\w)-(?=\d)")
_SENTENCE_END = re.compile(r"[.!?][\"”’')\]]*\s")
_ATX = re.compile(r"^ {0,3}#{1,6}[ \t]+\S")
_REFS = re.compile(r"\[\s*\d{1,3}(?:\s*[,–-]\s*\d{1,3})*\s*\]")        # [12], [3, 4]
_MARKER = re.compile(r"([^\W\d_]{2}[.,;:!?\"”’')\]]+)(\d{1,3})(?=\s|$)")
# The same, set off by spaces: "any year. 1 Nobody", or opening the next line.
_SPACED = re.compile(r"([^\W\d_][.,;:!?\"”’')\]] )(\d{1,3})(?= [A-Z“\"(]|$)")
_ELLIPSIS = re.compile(r"\[\s*(?:…|\.\s?\.\s?\.)\s*\]|\(\s*(?:…|\.\.\.)\s*\)|…|\.\s?\.\s?\.")
_BRACKET = re.compile(r"\[[^\]]*\]")


def normalise(s: str) -> str:
    # Composed, so accents and umlauts stay: "schon" is not "schön".
    s = unicodedata.normalize("NFKC", s)
    s = s.replace("\u00ad", "").replace("−", "-")
    s = re.sub(r"(\w)[-‐‑](\w)", r"\1\2", s)      # four-room = fourroom
    return unicodedata.normalize("NFC", s.casefold())


def tokens(s: str) -> list[str]:
    return [t for t in _WORD.findall(normalise(s)) if t[0] != _OPTIONAL]


def length(words: list[str]) -> float:
    """Length in words; two characters of an unspaced script count as one."""
    return sum(0.5 if _IS_UNSPACED.fullmatch(w) else 1 for w in words)


# ── page furniture ──────────────────────────────────────────────────────────

PAGE_NUMBER = re.compile(r"^\W*(?:page\s+|p\.\s*)?(\d{1,4}|[ivxl]{1,7})(?:\s+of\s+\d+)?\W*$", re.I)


def _shape(line: str) -> str:
    return re.sub(r"\d+", "#", " ".join(line.split()).lower())


def edges(lines: list[str]) -> list[int]:
    """Indexes of the first and last two non-blank lines of a page."""
    full = [i for i, l in enumerate(lines) if l.strip()]
    return sorted(set(full[:2] + full[-2:]))


def strip_furniture(pages: list[dict]) -> list[list[str]]:
    """Lines of each page without page numbers and running heads (edges only)."""
    split = [p["text"].split("\n") for p in pages]
    seen = Counter()
    for lines in split:
        seen.update({_shape(lines[i]) for i in edges(lines) if len(lines[i].strip()) <= 160})
    need = max(2, math.ceil(len(pages) * 0.25))
    out = []
    for page, lines in zip(pages, split):
        printed = page.get("printed")
        drop = set()
        for i in edges(lines):
            line = lines[i].strip()
            own_number = printed and len(line) <= 80 and re.search(
                rf"^{re.escape(printed)}\s|\s{re.escape(printed)}$", line)
            if PAGE_NUMBER.match(line) or seen[_shape(lines[i])] >= need or own_number:
                drop.add(i)
        kept = [l for i, l in enumerate(lines) if i not in drop]
        out.append(_mark_footnote_numbers(kept))
    return out


def _split_footnotes(lines: list[str]) -> tuple[list[str], int]:
    """A page's paragraphs, and where the footnotes at its foot begin. A note opens
    with its number or mark, which pdftotext may set as a paragraph of its own."""
    paras = re.split(r"\n\s*\n", "\n".join(lines).strip())
    bare = [bool(re.fullmatch(r"(?:[\s\x02]*(?:\d{1,3}|[*†‡]))+\s*", para)) for para in paras]
    # LaTeX footnotes often come out as all the numbers, then all the texts.
    texts = len(paras)
    while texts > 0 and not bare[texts - 1]:
        texts -= 1
    first, numbers = texts, 0
    while first > 1 and bare[first - 1]:
        first -= 1
        numbers += len(paras[first].split())
    if 0 < len(paras) - texts <= numbers:
        return paras, first
    start = i = len(paras)
    while i > 1:
        i -= 1
        if re.match(r"[\s\x02]*(?:\d{1,3}(?!\d|[.,]\d)|[*†‡])", paras[i]):
            start = i
        elif not bare[i - 1]:
            break
    return paras, start


def _mark_footnote_numbers(lines: list[str]) -> list[str]:
    """A raised footnote number on a line of its own is optional only if a
    footnote at the foot of the same page carries that number."""
    paras, start = _split_footnotes(lines)
    notes = {n for para in paras[start:] for n in re.findall(r"(?m)^\s*(\d{1,3})(?![\d.,])", para)}
    return [_OPTIONAL + l.strip() if l.strip() in notes else l for l in lines]


def _without_footnotes(lines: list[str]) -> list[str]:
    paras, start = _split_footnotes(lines)
    return "\n\n".join(paras[:start]).split("\n")


# ── the document as words ───────────────────────────────────────────────────

def _forms(w: str) -> set[str]:
    """What a quote may write for this word: itself, or without a footnote number."""
    out = {w.lstrip(_OPTIONAL)}
    m = re.fullmatch(r"([^\W\d_]{2,})\d{1,3}", w) or re.fullmatch(r"(\d{4})[.,]\d{1,3}", w)
    if m:
        out.add(m.group(1))
    return out


def _standalone_heading(line: str) -> bool:
    """Recognise an ATX heading, keeping ambiguous continuations in scope."""
    if not _ATX.match(line) or line.endswith((":", ",", "-", "–", "—", "\\")):
        return False
    words = tokens(line)
    # All three look-back words must be inside the heading. Keep dangling
    # negatives and constructions such as "refused to" attached to the text.
    return (len(words) >= 3 and words[-1] not in BEFORE_NEGATIONS | NEGATING_VERBS
            and not (words[-2] in NEGATING_VERBS and words[-1] == "to"))


class Doc:
    """All pages as one word list, remembering which page(s) each word is on."""

    def __init__(self, page_lines: list[list[str]], *, markdown=False):
        joined: list[list] = []                      # [line, first page, last page]
        for k, lines in enumerate(page_lines):
            for line in lines:
                line = line.rstrip()
                if not line.strip():
                    continue
                prev = joined[-1] if joined else None
                if prev and re.search(r"[^\W\d_][-‐‑\u00ad]$|\d[-‐‑]$", prev[0]):
                    head, _, rest = line.lstrip().partition(" ")
                    prev[0] = prev[0][:-1] + head
                    prev[2] = k
                    line = rest
                    if not line:
                        continue
                joined.append([line, k, k])
        self.words: list[str] = []
        self.first: list[int] = []
        self.last: list[int] = []
        self.stops = [0]                             # words that open a sentence
        self.section_openers: dict[int, str] = {}   # exact first lines following Markdown headings
        heading = False
        before = ""                                  # end of the previous line
        tail = ""                                    # what followed the last word
        for line, a, b in joined:
            if markdown:
                if heading and _SENTENCE_END.search(line + " "):
                    self.section_openers[len(self.words)] = line
                heading = _standalone_heading(line)
            line = _SPACED.sub(lambda m: m.group(1) + _OPTIONAL + m.group(2),
                               f"{before} {line}")[len(before) + 1:]
            before = line[-2:]
            line = _MARKER.sub(lambda m: m.group(1) + " " + _OPTIONAL + m.group(2), line)
            # The source's own [12] references: a quote may keep or leave them.
            line = _REFS.sub(lambda m: " ".join(
                _OPTIONAL + d for d in re.findall(r"\d+", m.group(0))), line)
            line = normalise(line)
            found = list(_WORD.finditer(line))
            end = 0
            for n, match in enumerate(found):
                w = match.group(0)
                gap = tail + line[end:match.start()]
                if _SENTENCE_END.search(gap) or (       # no space follows "。"
                        self.words and _IS_UNSPACED.match(self.words[-1])
                        and re.search("[。!?]", gap)):
                    self.stops.append(len(self.words))
                tail, end = "", match.end()
                self.words.append(w)
                self.first.append(a)
                self.last.append(b if n == len(found) - 1 else a)
            tail += line[end:] + " "
        if _SENTENCE_END.search(tail):
            self.stops.append(len(self.words))
        self.index: dict[str, list[int]] = {}
        for i, w in enumerate(self.words):
            for form in _forms(w):
                self.index.setdefault(form, []).append(i)

    def match_at(self, frag: list[str], start: int) -> int | None:
        """End (exclusive) of `frag` read from `start`, or None."""
        j = start
        for i, w in enumerate(frag):
            while j < len(self.words):
                if w in _forms(self.words[j]):
                    break
                if i and self.words[j].startswith(_OPTIONAL):
                    j += 1
                    continue
                return None
            else:
                return None
            j += 1
        return j

    def span_words(self, a: int, b: int) -> str:
        return " ".join(w.lstrip(_OPTIONAL) for w in self.words[a:b])


# ── the quote ───────────────────────────────────────────────────────────────

def parse_quote(quote: str) -> tuple[list[list[str]], bool, bool]:
    """The words between the cut marks, and whether a cut opens or closes the quote.
    Any other [brackets] are punctuation: the words inside must stand in the source."""
    parts = [tokens(p) for p in _ELLIPSIS.split(quote)]
    return ([p for p in parts if p], len(parts) > 1 and not parts[0],
            len(parts) > 1 and not parts[-1])


def occurrences(doc: Doc, frags: list[list[str]], lead: bool = False, trail: bool = False,
                limit: int = 50):
    """(start, end, hidden) for each way the fragments stand in order. `hidden`
    lists what the cuts skip wherever that holds a negation or limiting word. A
    cut at either edge skips the rest of its sentence."""
    loaded = NEGATIONS | LIMITING
    for start in doc.index.get(frags[0][0], []):
        end = doc.match_at(frags[0], start)
        if end is None:
            continue
        cuts = []
        if lead:
            cuts.append((doc.stops[bisect.bisect_right(doc.stops, start) - 1], start))
        for frag in frags[1:]:
            for at in doc.index.get(frag[0], []):
                if at < end or at - end > CUT_REACH:
                    continue
                stop = doc.match_at(frag, at)
                if stop is None:
                    continue
                cuts.append((end, at))
                end = stop
                break
            else:
                end = None
                break
        if end is None:
            continue
        if trail:
            i = bisect.bisect_left(doc.stops, end)
            cuts.append((end, doc.stops[i] if i < len(doc.stops) else len(doc.words)))
        yield start, end, [doc.span_words(a, b) for a, b in cuts
                           if loaded & set(doc.words[a:b])]
        limit -= 1
        if not limit:
            return


def negation_before(doc: Doc, start: int, quote: str = "") -> str:
    """The up to three words before `start`, in its sentence, if they negate it."""
    stop = doc.stops[bisect.bisect_right(doc.stops, start) - 1]
    # An intact opening paragraph line begins outside the preceding heading.
    # Never shorten the search for partial quotes, omitted words or edge cuts.
    if doc.section_openers.get(start) == quote and not _ELLIPSIS.search(quote):
        stop = start
    before = []
    i = start
    while i > stop and len(before) < 3:
        i -= 1
        if not doc.words[i].startswith(_OPTIONAL):
            before.insert(0, doc.words[i])
    after = before[1:] + doc.words[start:start + 1]
    for word, following in zip(before, after):
        if (word in NEGATING_VERBS and following == "to") or (
                word in BEFORE_NEGATIONS and (word, following) not in
                {("not", "only"), ("no", "doubt")}):
            return " ".join(before)
    return ""


# ── diagnosis of a miss ─────────────────────────────────────────────────────

def _diagnose(doc: Doc, frag: list[str]) -> dict:
    """Closest passage to a fragment that does not stand as written."""
    n = len(frag)
    votes = Counter()
    for i, w in enumerate(frag):
        for at in doc.index.get(w, [])[:400]:
            votes[(at - i) // 5] += 1
    best = None
    letters = "".join(frag)
    grams = {letters[i:i + 5] for i in range(max(len(letters) - 4, 1))}
    scrambled = False
    for bucket, _ in votes.most_common(8):
        lo = max(bucket * 5 - n // 3 - 5, 0)
        window = [w.lstrip(_OPTIONAL) for w in doc.words[lo:lo + n + 2 * (n // 3) + 15]]
        blocks = [b for b in difflib.SequenceMatcher(None, frag, window, autojunk=False)
                  .get_matching_blocks() if b.size]
        if not blocks:
            continue
        cover = sum(b.size for b in blocks) / n
        if best is None or cover > best[0]:
            best = (cover, lo, window, blocks)
        wide = "".join(doc.words[max(lo - n, 0):lo + 3 * n])
        wgrams = {wide[i:i + 5] for i in range(max(len(wide) - 4, 1))}
        if len(grams & wgrams) / len(grams) >= 0.9 and n >= 8:
            scrambled = True
    if best is None:
        return {"kind": "not-found", "diffs": []}
    cover, lo, window, blocks = best
    a = max(blocks[0].b - blocks[0].a, 0)
    b = min(blocks[-1].b + blocks[-1].size + n - (blocks[-1].a + blocks[-1].size), len(window))
    passage = window[a:b]
    start = {"start": lo + a}
    if letters in "".join(passage) and cover < 1:
        return {"kind": "layout", "diffs": [], **start,
                "detail": "the letters match but the word breaks differ: check by eye"}
    diffs = [{"quote": " ".join(frag[i1:i2]), "source": " ".join(passage[j1:j2])}
             for op, i1, i2, j1, j2 in
             difflib.SequenceMatcher(None, frag, passage, autojunk=False).get_opcodes()
             if op != "equal"]
    if scrambled and cover < 0.8:
        return {"kind": "layout", "diffs": [], **start}
    if cover >= NEAR:
        only_left_out = all(not d["quote"] and not (set(d["source"].split()) & NEGATIONS
                            or re.search(r"\d", d["source"])) for d in diffs)
        return {"kind": "gap" if only_left_out else "altered", "diffs": diffs, **start}
    return {"kind": "not-found", "diffs": []}


# ── checking ────────────────────────────────────────────────────────────────

def cited_range(page: str) -> tuple[str, str] | None:
    """"47", "47-48", "147–8" or "xii" as (first, last) printed labels."""
    m = re.fullmatch(r"\s*(\d+|[ivxl]+)\s*(?:[-–—]\s*(\d+|[ivxl]+))?\s*", page, re.I)
    if not m:
        return None
    a, b = m.group(1).lower(), (m.group(2) or m.group(1)).lower()
    if a.isdigit() and b.isdigit() and len(b) < len(a):
        b = a[:len(a) - len(b)] + b
    return a, b


class Source:
    """One source's pages, prepared once and reused for all its notes."""

    def __init__(self, pages: list[dict], *, markdown=False):
        self.pages = pages
        clean = strip_furniture(pages)
        # Leave ambiguous markup (including fenced code and comments) conservative.
        markdown = markdown and not re.search(r"`{3,}|~{3,}|<!--", pages[0]["text"])
        self.clean = Doc(clean, markdown=markdown)
        self.no_footnotes = Doc([_without_footnotes(l) for l in clean])
        self.raw = Doc([p["text"].split("\n") for p in pages], markdown=markdown)

    def check(self, quote: str, page: str | None) -> dict:
        """kind: ok, too-short, altered, gap, layout, not-found, no-text or wrong-page."""
        frags, lead, trail = parse_quote(quote)
        if sum(map(length, frags)) < MIN_WORDS or (
                len(frags) > 1 and min(map(length, frags)) < MIN_FRAGMENT):
            return _result("too-short", f"needs {MIN_WORDS} words, and {MIN_FRAGMENT} on "
                                        "each side of a cut, to prove anything")
        cited = cited_range(page) if page is not None else None
        hits = []                       # (printed labels, hidden, negation before)
        opening = {}                    # page -> negation, footnotes set aside
        for doc in (self.no_footnotes, self.clean, self.raw):
            if doc is self.raw and hits:        # running heads would part "not" from the quote
                break
            for start, end, hidden in occurrences(doc, frags, lead, trail):
                first, last = doc.first[start], doc.last[end - 1]
                before = negation_before(doc, start, quote)
                if start == 0 or doc.last[start - 1] < first:     # opens its page
                    before = opening.setdefault(first, before) or before
                # Footnotes may only be skipped to carry a quote over a page break.
                if doc is self.no_footnotes and first == last:
                    continue
                hits.append(((self.pages[first].get("printed"),
                              self.pages[last].get("printed")), hidden, before))
        if not hits:
            result = self._miss(frags, cited)
            if _BRACKET.search(_ELLIPSIS.sub(" ", _REFS.sub(" [] ", quote))):
                result["detail"] += " (words in [brackets] must stand in the source; only " \
                                    "[…] marks a cut)"
            return result
        right = [h for h in hits
                 if cited and tuple((x or "").lower() for x in h[0]) == cited]
        pool = right or hits
        clean = [h for h in pool if not h[1] and not h[2]]
        if not clean and not any(not h[1] for h in pool):
            skipped = pool[0][1]
            words = sorted({w for part in skipped for w in part.split()} & (NEGATIONS | LIMITING))
            return _result("altered", "a cut skips a negation or limiting word: " + ", ".join(words),
                           [{"quote": "[…]", "source": part} for part in skipped])
        if not clean:
            before = next(h[2] for h in pool if not h[1])
            return _result("altered", f"the source has '{before}' just before the quote: start "
                           "the quote earlier", [{"quote": "", "source": before}])
        return self._check_page(clean[0][0], page, cited, bool(right))

    def _check_page(self, labels, page, cited, right) -> dict:
        known = any(p.get("printed") for p in self.pages)
        on = f"{labels[0]}" if labels[0] == labels[1] else f"{labels[0]}–{labels[1]}"
        if page is None:
            if known or self._shows_numbers():
                return _result("wrong-page", "the note gives no page, but the source has printed "
                               "pages" + (f" (quote is on p. {on})" if all(labels) else ""))
            return _result("ok")
        if not cited:
            return _result("wrong-page", f"cannot read the page {page!r}")
        if not known:
            return _result("wrong-page", f"p. {page} cannot be verified: no printed page numbers "
                           "are known for this source")
        if not all(labels):
            return _result("wrong-page", f"p. {page} cannot be verified: the page the quote "
                           "stands on has no known printed number")
        if not right:
            return _result("wrong-page", f"cited p. {page}, stands on p. {on}")
        return _result("ok")

    def _shows_numbers(self) -> bool:
        """A multi-page source with a bare number at some page edge is paginated."""
        if len(self.pages) < 2:
            return False
        for p in self.pages:
            lines = p["text"].split("\n")
            if any(PAGE_NUMBER.match(lines[i].strip()) for i in edges(lines)):
                return True
        return False

    def _miss(self, frags, cited) -> dict:
        if cited:
            there = [p for p in self.pages if (p.get("printed") or "").lower() in cited]
            if there and all(len(p["text"].strip()) < 20 for p in there):
                return _result("no-text", "the cited page has no text layer: check it by eye")
        bad = [_diagnose(self.clean, f) for f in frags
               if next(occurrences(self.clean, [f]), None) is None]
        if not bad:
            return _result("not-found", "the parts are there, but not in this order or this close")
        kind = next(k for k in ("not-found", "altered", "gap", "layout")
                    if any(d["kind"] == k for d in bad))
        hit = [d for d in bad if d["kind"] == kind]
        detail = hit[0].get("detail") or {
            "not-found": "nothing in the source matches",
            "altered": "the wording differs from the source",
            "gap": "the source has words the quote leaves out without […]",
            "layout": "the words are there but their order in the extracted text differs: "
                      "check by eye"}[kind]
        if "start" in hit[0]:
            label = self.pages[self.clean.first[hit[0]["start"]]].get("printed")
            if label:
                detail += f" (closest passage: p. {label})"
        return _result(kind, detail, [x for d in hit for x in d["diffs"]])


def _result(kind: str, detail: str = "", diffs: list | None = None) -> dict:
    return {"kind": kind, "detail": detail, "diffs": diffs or []}
