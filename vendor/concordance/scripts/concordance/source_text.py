"""The one reader and the one matcher for Concordance source files.

Every command that looks for words in a source goes through this module, so the
step that saves evidence and the step that checks it cannot disagree.

A file becomes a list of :class:`Block` objects, one per paragraph, list item,
table row or heading, holding the text a reader sees. Raised and lowered text
stays marked as such. A quote is looked up inside one block at a time (or across
one PDF page break) and may only be bounded by what an allow-list names: space,
brackets, quote marks, ordinary punctuation and dashes that do not join words.
Anything else beside it refuses the match. Quote-mark shape, the way an accented
letter is stored, joined letters, soft hyphens and kinds of space are treated as
equal (:func:`fold`). A match that needed more than that has ``same_marks``
False and is not exact; ``notes`` says what a person should look at.
Nothing here scores similarity into a match: :func:`closest` returns a hint for a
person to read and nothing else.

Stdlib only. PDF files need ``pdftotext``; ``pdftohtml`` and ``pdfinfo`` from the
same package are used when present.
"""
from __future__ import annotations

import bisect
import concurrent.futures
import contextlib
import difflib
import functools
import hashlib
import html
import re
import shutil
import signal
import subprocess
import threading
import unicodedata
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

__all__ = [
    "Block", "Hint", "MarkedMatch", "Match", "SourceError", "SourceText",
    "closest", "find_marked_quote", "find_quote", "fold", "from_stored",
    "from_text", "load_source", "stored_form",
]


class SourceError(Exception):
    """A source could not be read. The message says what to do next."""


MAX_BYTES = 60 * 1024 * 1024     # largest source file that is read
MAX_SECONDS = 60.0          # longest a source may take to load
MAX_PIECES = 20             # most pieces an edited quote may have

_SHY = "\u00ad"             # soft hyphen
_RAISED = "\u2063"          # invisible: raised or lowered text starts here
_END = "\u2062"             # invisible: and ends here
_JOINT = "-" + _SHY         # a hyphen that ended a line, between two letters

NOTE_OMITTED = "same words, a raised number left out"
NOTE_PLAIN = "same words, raised or lowered text typed plain"
NOTE_JOINT = "a word was split by a hyphen at a line end; check how it is spelled"
NOTE_CAPITAL = "only the first letter's capital differs"
NOTE_PAGE = "runs across a page break"
NOTE_PAGE_NUMBER = "same words, a printed page number left out"
NOTE_UNPLACED = "raised text in this PDF could not be read for certain; check the numbers"
NOTE_BROKEN = ("a line-end hyphen on this PDF page could not be placed; "
               "check the words and numbers")
NOTE_SPLIT_NUMBER = "a number was split at a line end; check it"


@dataclass
class Block:
    text: str
    heading_path: tuple = ()
    is_heading: bool = False
    page: int | None = None
    level: int = 0          # heading level 1 to 6, 0 for anything else
    markup: str = ""        # for a heading, "## Title" form
    item: bool = False      # part of a list


@dataclass
class SourceText:
    path: Path | None
    kind: str
    sha256: str
    blocks: list
    structured: bool = True     # False when paragraphs and headings are unknown
    unread: str = ""            # "page 2 has no readable text"
    doubtful: frozenset = frozenset()   # PDF pages whose raised text is unsure
    broken: frozenset = frozenset()     # PDF pages with a line-end hyphen unplaced
    _cache: dict = field(default_factory=dict, repr=False, compare=False)

    def sentence(self, index: int, start: int, end: int) -> str:
        """The sentence around [start, end) of a block, longer when unsure."""
        return _context(self, index, start, end)[0]

    def folded(self, index: int):
        """(matching text, start offsets, end offsets) of one block, cached."""
        if index not in self._cache:
            self._cache[index] = _loose(self.blocks[index].text)
        return self._cache[index]


@dataclass
class Match:
    same_marks: bool
    text: str
    context: str
    heading_path: tuple
    page: int | None
    block_index: int
    start: int = 0          # offsets of ``text`` inside the block's text
    end: int = 0
    continues: str | None = None    # "5 million" when the quote stops at the 5
    notes: list = field(default_factory=list)   # what a person should look at
    end_block: int | None = None    # set when ``end`` is in a later block
    whole_sentence: bool = False    # True only when surely whole sentences
    before: str = ""        # the sentence before the context
    after: str = ""         # and the one after it
    lead: str = ""          # "These claims are false:", above this list item


@dataclass
class MarkedMatch:
    pieces: list            # one Match per unedited piece
    omitted: list           # source words left out between the pieces
    context: str
    heading_path: tuple
    page: int | None
    block_index: int


@dataclass
class Hint:
    passage: str
    differences: list       # (operation, words in the quote, words in the source)
    heading_path: tuple
    page: int | None
    block_index: int


# ------------------------------------------------------------------- fold --

_ZERO_IN_NUMBER = re.compile("(?<=\\d)[\u200b-\u200f\u2060\ufeff]+(?=\\d)")
_SINGLE_MARKS = "\u2018\u2019\u201a\u201b\u02bc\u02bb\u1fbd\u1fbf\u05f3\u2039\u203a"
_DOUBLE_MARKS = "\u201c\u201d\u201e\u201f\u00ab\u00bb\u05f4"
_MARKS = {**{c: "'" for c in _SINGLE_MARKS}, **{c: '"' for c in _DOUBLE_MARKS}}
_JOINED = {"\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi",
           "\ufb04": "ffl", "\ufb05": "st", "\ufb06": "st"}


_MARK_TABLE = str.maketrans(_MARKS)
# characters that change the length of a text when folded
_NEEDS_MAP = re.compile("[\u00ad\ufb00-\ufb06]")


def _fold_map(text: str, marks: bool = True, hyphens=()):
    """Fold *text* and remember which original characters each result came from."""
    if " ".join(text.split(" ")) == text and (text.isascii() or not _NEEDS_MAP.search(text))             and " ".join(text.split()) == text:
        if text.isascii() or unicodedata.is_normalized("NFC", text):
            # one character in, one out: nothing to keep track of
            folded = text.translate(_MARK_TABLE) if marks and not text.isascii() else text
            return folded, range(len(text)), range(1, len(text) + 1)
    # A soft hyphen between digits is a real one, and so is one whose position
    # is in *hyphens*. Any other is dropped.
    kept = []
    for i, ch in enumerate(text):
        if ch == _SHY:
            left, right = text[i - 1:i], text[i + 1:i + 2]
            if i in hyphens or (left.isdigit() and right.isdigit()):
                ch = "-"
            else:
                continue
        kept.append((ch, i))
    # Group each base character with what composes onto it, so NFC can be
    # applied piece by piece without losing positions.
    clusters: list[list] = []
    for ch, i in kept:
        if clusters:
            previous = clusters[-1][0]
            if unicodedata.combining(ch) or (
                    ord(ch) > 0x7f
                    and unicodedata.normalize("NFC", previous + ch)
                    != unicodedata.normalize("NFC", previous)
                    + unicodedata.normalize("NFC", ch)):
                clusters[-1][0] = previous + ch
                clusters[-1][2] = i + 1
                continue
        clusters.append([ch, i, i + 1])

    out: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    for piece, start, end in clusters:
        for ch in unicodedata.normalize("NFC", piece):
            ch = _JOINED.get(ch, ch)
            if marks:
                ch = _MARKS.get(ch, ch)
            if ch.isspace():
                if out and out[-1] == " ":
                    ends[-1] = end
                    continue
                ch = " "
            for single in ch:
                out.append(single)
                starts.append(start)
                ends.append(end)
    low, high = 0, len(out)
    while low < high and out[low] == " ":
        low += 1
    while high > low and out[high - 1] == " ":
        high -= 1
    return "".join(out[low:high]), starts[low:high], ends[low:high]


def fold(text: str) -> str:
    """The narrow fold: quote marks, NFC, joined letters, soft hyphens, spaces.

    Never NFKC: a superscript two stays different from the digit two.
    """
    return _fold_map(text)[0]


_LOOSE = [
    (re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2069\u061c\ufeff]"), ""),
    (re.compile("``|''"), '"'),
    (re.compile(r"\u2026|\.(?: ?\.){2}"), "..."),
    (re.compile(r" (?=\.\.\.|[;!?)\]}]|[,:.](?!\d))"), ""),
    (re.compile(r"(?<=[(\[{]) "), ""),
    (re.compile(r"(?:(?<=[^\W\d_]/)) (?=[^\W\d_])"), ""),
]


def _loose(text: str, hyphens=()):
    """The fold used for matching, which also reads past extraction spacing."""
    h, starts, ends = _fold_map(text, hyphens=hyphens)
    for pattern, replacement in _LOOSE:
        if not pattern.search(h):
            continue
        out, new_starts, new_ends, last = [], [], [], 0
        for found in pattern.finditer(h):
            low, high = found.span()
            out.append(h[last:low] + replacement)
            new_starts += starts[last:low]
            new_ends += ends[last:low]
            if replacement:
                new_starts += [starts[low]] * len(replacement)
                new_ends += [ends[high - 1]] * len(replacement)
            last = high
        out.append(h[last:])
        h = "".join(out)
        starts = new_starts + list(starts[last:])
        ends = new_ends + list(ends[last:])
    return h, starts, ends


# ------------------------------------------------------------ word edges --
#
# An allow-list: a quote may only be bounded by what is named here.

_OPENERS = "([{\u3008\u300a\u300c\u300e\u3010\u3014\uff08\uff3b\uff5b"
_CLOSERS = ")]}\u3009\u300b\u300d\u300f\u3011\u3015\uff09\uff3d\uff5d"
_QUOTES = "'\""
_WIDE_PUNCT = "\u3001\u3002\uff0c\uff0e\uff1a\uff1b\uff01\uff1f"
_STOPS = ".,:;!?" + _WIDE_PUNCT
_EM_DASHES = "\u2014\u2015"
_JOINERS = "-\u2010\u2011\u2012\u2013\u2212\uff0d"
_SIGNS = "-\u2212\u2013\u2012\uff0d+\u00b1"
_GROUP_SPACES = "\u00a0\u2007\u2009\u202f"
# A comparison or "about" sign is part of the number after it.
_COMPARISONS = "<>~=\u2260\u00ac\u2264\u2265\u2a7d\u2a7e\u2272\u2273\u223c\u2248\u2243\u2245\u226a\u226b"
_BEFORE_SIGNED = frozenset(
    "to of by at from than was is were are near about between reached".split())
# "3 x 10-5" and "5 +- 2" are one quantity.
_QUANTITY = re.compile(
    r"\d ?(?:[\u00d7\u00b1] ?[-\u2212]?|x ?(?=10(?:[\^\-\u2212\u2070-\u209f\u00b9\u00b2\u00b3])))\d")
# The only words after which digit groups stay apart: "Table 3 200 mice".
_LABEL = re.compile(
    r"(?<![\w-])(?:GPT|Llama|No\.|(?i:table|figure|section|chapter|part|vol\.?)) $")
_OPENING_QUOTE = {
    "'": re.compile(r"(?<!\w)'(?!(?:tis|twas|em|til)\b)", re.IGNORECASE),
    '"': re.compile(r'(?<!\w)"'),
}
_PREFIX_DASH = re.compile(r"(?<!\w)(?:non|un|anti|pre|post|ex|self|co|re|sub)[\u2014\u2015]$",
                          re.IGNORECASE)
_CJK = re.compile(
    "[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u4dbf"
    "\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0003ffff]")
_CJK_NUMERALS = "\u3007\u4e00\u4e8c\u4e09\u56db\u4e94\u516d\u4e03\u516b\u4e5d\u5341\u767e\u5343\u4e07\u4ebf\u5146"


def _wordish(ch: str) -> bool:
    return ch == "_" or unicodedata.category(ch)[0] in "LNM"


def _currency(ch: str) -> bool:
    return unicodedata.category(ch) == "Sc"


@functools.lru_cache(maxsize=8)
def _first_opening(mark: str, h: str) -> int:
    """Where the first opening quote mark of *h* is; past the end if none."""
    found = _OPENING_QUOTE[mark].search(h)
    return found.start() if found else len(h)


def _script_boundary(h: str, k: int) -> bool:
    """Chinese, Japanese, Thai and the like are written without spaces."""
    a, b = h[k - 1], h[k]
    if not (_CJK.match(a) or _CJK.match(b)) or unicodedata.category(b)[0] == "M":
        return False
    return not all(c.isdigit() or c in _CJK_NUMERALS for c in (a, b))


def _digit_run(h: str, end: int) -> int:
    """Where the run of digits that stops before *end* begins."""
    while end > 0 and h[end - 1].isdigit():
        end -= 1
    return end


def _names_the_number(h: str, start: int) -> bool:
    """True when the digits at *start* belong to a name or label: GPT-3, Table 3."""
    if start and _wordish(h[start - 1]):
        return True
    if start >= 2 and h[start - 1] in _JOINERS and _wordish(h[start - 2]):
        return True
    return bool(_LABEL.search(h, max(0, start - 12), start))


def _groups_thousands(h: str, space: int, narrow: bool) -> bool:
    """True when the space at *space* is inside a number such as 12 500 000.

    The first group stands alone and the last is not followed by a letter. With
    an ordinary space it is also one to three digits and then groups of exactly
    three, so a year followed by a count ("in 1939 200 men") is two numbers. A
    no-break or thin space (*narrow*) says the grouping itself, label or not.
    """
    if not narrow and (not h[space + 1:space + 4].isdigit()
                       or h[space + 4:space + 5].isdigit()):
        return False
    after = space + 1
    while after < len(h) and h[after].isdigit():
        after += 1
    while re.match(r" \d{3}(?!\d)", h[after:after + 5]):
        after += 4
    if not narrow and h[after:after + 1].isalpha():     # 175B
        return False
    end = space
    while True:
        start = _digit_run(h, end)
        size = end - start
        if not narrow and (not 1 <= size <= 3 or (
                start >= 2 and h[start - 1] in ".," and h[start - 2].isdigit())):
            return False
        if size <= 3 and start >= 2 and h[start - 1] == " " and h[start - 2].isdigit():
            end = start - 1
            continue
        return narrow or not _names_the_number(h, start)


def _fraction(h: str, at: int) -> bool:
    return bool(re.compile(r"\d+/\d").match(h, at)) or (
        unicodedata.category(h[at]) == "No" and "FRACTION" in unicodedata.name(h[at], ""))


def _splits(h: str, space: int, narrow) -> bool:
    """True when the space at *space* does not separate two words or numbers."""
    if not 0 < space < len(h) - 1:
        return False
    left, right = h[space - 1], h[space + 1]
    numeric = right.isdigit() or right == "." or _currency(right)
    if left.isdigit() and right.isdigit() and _groups_thousands(h, space, narrow()):
        return True
    if left.isdigit() and right in ".,:" and h[space + 2:space + 3].isdigit():   # 5 ,000
        return True
    if left.isdigit() and _fraction(h, space + 1):              # 2 1/2
        return True
    if left in _SIGNS and numeric:                               # "averaged - 5"
        if left in "\u2212\u00b1":
            return True
        if space >= 2 and (h[space - 2] == " " or h[space - 2] in _OPENERS):
            prior = h[max(0, space - 20):space - 1].rstrip()
            # an en dash after a digit is a range; a dash opening a block, a bullet
            if prior and not (left == "\u2013" and prior[-1].isdigit()):
                return True
    if (left in "^/\u2044" or _currency(left)) and (numeric or right in _SIGNS):
        return True
    if (left == "x" and right.isdigit() and space >= 3 and h[space - 2] == " "     # 3 x 5
            and h[space - 3].isdigit()):
        return True
    if left == ":" and right.isdigit() and h[:space - 1].rstrip()[-1:].isdigit():
        return True
    if left.isdigit() and right in "^/\u2044:" and h[space + 2:space + 4].lstrip()[:1].isdigit():
        return True
    if left in _COMPARISONS and (numeric or right in _SIGNS):
        if not (left == ">" and space >= 2 and h[space - 2] == "-"):    # an arrow
            return True
    # "non- violent" and "non -violent" are one word badly spaced
    if (left in "-\u2010\u2011" and space >= 2 and _wordish(h[space - 2]) and _wordish(right)
            and not re.compile(r"(?:and|or|to|nor)\b").match(h, space + 1)):
        return True
    if right in _JOINERS and space + 2 < len(h) and h[space + 2].isalpha():
        return True
    low = max(0, space - 6)
    return any(found.start() < space - low < found.end()
               for found in _QUANTITY.finditer(h[low:space + 8]))


def _starts_clean(h: str, k: int, long: bool) -> bool:
    """May a quote start at h[k]?"""
    if k == 0 or h[k] in _EM_DASHES:
        return True
    if _PREFIX_DASH.search(h, max(0, k - 6), k):            # "non\u2014violent"
        return False
    at = k
    while at and h[at - 1] in _QUOTES:
        at -= 1
    if not at:
        return True
    before = h[at - 1]
    if before == " " or before in _OPENERS or before in _EM_DASHES or before in _WIDE_PUNCT:
        return True
    if h[max(0, at - 3):at] == "..." or (h[max(0, at - 2):at] == "--" and not h[at].isdigit()):
        return True
    return long and at == k and _script_boundary(h, k)


def _ends_clean(h: str, k: int, long: bool) -> bool:
    """May a quote end just before h[k]?"""
    if k >= len(h) or h[k - 1] in _EM_DASHES:
        return True
    at = k
    while at < len(h) and h[at] in _QUOTES + _CLOSERS:
        mark = h[at]
        # after "s" or a digit a mark closes a quotation only if one was opened
        if (at == k and mark in _QUOTES and (h[at - 1].isdigit() or (mark == "'" and h[at - 1] in "sS"))
                and _first_opening(mark, h) >= k):
            return False
        at += 1
    if at >= len(h):
        return True
    after, following = h[at], h[at + 1:at + 2]
    if after in _EM_DASHES:
        return not _PREFIX_DASH.search(h[max(0, at - 6):at + 1])
    if after == " ":
        return True
    if after in _STOPS:
        if after in ".,:" and following.isdigit() or after == "." and following == "-":
            return False
        if after in ".:" and following.islower():
            return False
        return not (after == "." and following.isalpha() and h[at + 2:at + 3] == ".")
    if after == "-" and following == "-":
        return not h[at + 2:at + 3].isdigit()
    return long and at == k and _script_boundary(h, k)


_SCALE = re.compile(
    r"\s*((?:hundred|thousand|million|billion|trillion|per ?cent|bn|mn|tn|(?-i:k|M|B))(?![^\W\d_])"
    r"|%|\u2030|\u00b0\s?C(?![^\W\d_])|[\u00d7x]\s?10(?!\d))", re.IGNORECASE)


def _number_continues(text: str, low: int, high: int) -> str | None:
    """"5 million" when [low, high) stops at the 5 and the source goes on."""
    number = re.search(r"\d(?:[\d.,]*\d)?$", text[low:high])
    scale = _SCALE.match(text, high)
    if not number or not scale:
        return None
    return " ".join((number.group() + text[high:scale.end()]).split())


def _letter_soft_hyphens(text: str):
    """Positions of the soft hyphens that sit between two letters."""
    at = text.find(_SHY)
    while at >= 0:
        if text[at - 1:at].isalpha() and text[at + 1:at + 2].isalpha():
            yield at
        at = text.find(_SHY, at + 1)


def _written_hyphens(text: str, needle: str) -> set:
    """The soft hyphens of *text* that *needle* writes as ordinary hyphens."""
    found = set()
    for at in _letter_soft_hyphens(text):
        left = re.search(r"[^\W\d_]{1,2}$", text[max(0, at - 2):at])
        right = re.match(r"[^\W\d_]{1,2}", text[at + 1:at + 3])
        if left and right and f"{fold(left.group())}-{fold(right.group())}" in needle:
            found.add(at)
    return found


# -------------------------------------------------------------- readings --
#
# A block is read as written first. Where it holds raised text or a word broken
# at a line end, it is also read in the ways a person may have typed it.

_SUP_CHARS = "\u2070\u00b9\u00b2\u00b3\u2074\u2075\u2076\u2077\u2078\u2079\u207a\u207b\u207c\u207d\u207e\u207f"
_SUB_CHARS = "\u2080\u2081\u2082\u2083\u2084\u2085\u2086\u2087\u2088\u2089\u208a\u208b\u208c\u208d\u208e"
_PLAIN = str.maketrans(_SUP_CHARS + _SUB_CHARS,
                       "0123456789+\u2212=()n0123456789+\u2212=()")
_DIGITS_UP = _SUP_CHARS[:10]
_NUMBER_JOINT = re.compile(f"(?<=\\d[.,]){_SHY}(?=\\d)")
_FEATURES = re.compile(f"[{_SUP_CHARS}{_SUB_CHARS}{_RAISED}]|\\[(?:\\d|citation needed)")
_SCRIPT = re.compile(f"[{_SUP_CHARS}{_SUB_CHARS}{_RAISED}]")
_WORD_AHEAD = re.compile(r"[^\W\d_]{3}")
# one raised or lowered part, from where it starts to where it ends
_UNIT = re.compile(f"({_RAISED}+)([\\^_]?)([^{_RAISED}{_END}]*){_END}")
_LOWERED = re.compile(f"[{_SUB_CHARS}]+")
_UPPED = re.compile(f"[{_SUP_CHARS}]+")
_NOTE_LIST = re.compile("[\\d\u2020\u2021*\u00a7\u00b6]+(?:\\s?[,\u2013\\-]\\s?[\\d\u2020\u2021*\u00a7\u00b6]+)*")
_NOTE_MARKS = re.compile(
    # a raised note number (never part of a signed power), or an attached [3]
    f"(?<![{_SUP_CHARS}])\u207d?[{_DIGITS_UP}]+\u207e?(?![{_SUP_CHARS}])"
    f"|(?<=[^\\s{_RAISED}])\\[(?:\\d+(?:\\s?[,\u2013-]\\s?\\d+)*|citation needed)\\]")
# "2" with a raised 1 over a lowered 2 is two and a half, never 2/2 or 21/2
_PAIR_AFTER_DIGIT = re.compile(f"(?<=\\d)[{_SUP_CHARS}]+[/\u2044]?[{_SUB_CHARS}]+")


def _shown(text: str) -> str:
    """A block's text as a person should see it."""
    if _SHY in text or _RAISED in text or _END in text:
        return text.replace(_SHY, "").replace(_RAISED, "").replace(_END, "")
    return text


def _after_digit(text: str, at: int) -> bool:
    while at and text[at - 1] == _END:
        at -= 1
    return bool(at) and text[at - 1].isdigit()


def _edits(text: str, level: int, joined: bool):
    """(start, end, replacement) for one reading of *text*, and what it left out.

    Level 1 lets raised and lowered text be typed plain; level 2 also leaves out
    what may be a note. A raised part is only ever left out whole.
    """
    edits, omitted = [], []
    if joined:
        edits += [(m.start(), m.end(), "") for m in re.finditer(_JOINT, text)]
        edits += [(m.start(), m.end(), " ") for m in _NUMBER_JOINT.finditer(text)]
    if level:
        taken = [m.span() for m in _PAIR_AFTER_DIGIT.finditer(text)]

        def free(low, high):
            return not any(a < high and low < b for a, b in taken)

        def leave_out(low, high):
            edits.append((low, high, ""))
            omitted.append((low, high))
            taken.append((low, high))

        for m in _UNIT.finditer(text):
            low, high = m.span()
            marks, mark, content = m.groups()
            note = (len(marks) > 1 or content[:1] in "[{"
                    or (mark != "_" and _NOTE_LIST.fullmatch(content) is not None))
            if level == 2 and note and free(low, high):
                leave_out(low, high)
            elif free(low, high) and not (content[:1].isdigit() and _after_digit(text, low)):
                edits.append((low, high, content))
                taken.append((low, high))
        if level == 2:
            for m in _NOTE_MARKS.finditer(text):
                if free(*m.span()):
                    leave_out(*m.span())
        for pattern, lowered in ((_LOWERED, True), (_UPPED, False)):
            for m in pattern.finditer(text):
                low, high = m.span()
                if not free(low, high) or _after_digit(text, low):
                    continue                    # "10" and a raised 2 never become 102
                plain = m.group().translate(_PLAIN)
                if (not lowered and _WORD_AHEAD.match(text, high)      # not 12C
                        and (not low or not text[low - 1].isalnum())):
                    plain += " "                # a verse number: "15 That"
                edits.append((low, high, plain))
    return sorted(edits), omitted


def _reading(original: str, level: int, joined: bool, hyphens=None):
    """Loose text of one reading, offsets into *original*, and what was left out."""
    edits, omitted = _edits(original, level, joined)
    if not edits:
        h, starts, ends = _loose(original, hyphens or ())
        return h, starts, ends, omitted
    out, origin_start, origin_end, last = [], [], [], 0
    for low, high, replacement in edits + [(len(original), len(original), "")]:
        out.append(original[last:low] + replacement)
        origin_start += range(last, low)
        origin_end += range(last + 1, low + 1)
        origin_start += [low] * len(replacement)
        origin_end += [high] * len(replacement)
        last = high
    h, starts, ends = _loose("".join(out))
    return (h, [origin_start[i] for i in starts],
            [origin_end[i - 1] for i in ends], omitted)


def _needles(quote: str) -> list:
    # A soft hyphen typed in the quote may stand for nothing or for a hyphen.
    typed = set(_letter_soft_hyphens(quote))
    return [n for n in dict.fromkeys((_loose(quote)[0], _loose(quote, typed)[0])) if n]


def _find_in(original: str, needles, cache: dict, key) -> list:
    """[(start, end, notes)] where a needle sits cleanly in *original*."""
    levels = (0, 1, 2) if _FEATURES.search(original) else (0,)
    joins = ((False, True) if _JOINT in original or _NUMBER_JOINT.search(original)
             else (False,))
    found: dict = {}
    for needle in needles:
        hyphens = None
        if _SHY in original and "-" in needle:
            hyphens = _written_hyphens(original, needle)
        for level in levels:
            for joined in joins:
                if hyphens and not level and not joined:
                    reading = _reading(original, 0, False, hyphens)
                else:
                    slot = ("reading", key, level, joined)
                    if slot not in cache:
                        if not level and not joined and key in cache:
                            cache[slot] = (*cache[key], [])     # already folded
                        else:
                            cache[slot] = _reading(original, level, joined)
                    reading = cache[slot]
                h, starts, ends, omitted = reading
                at = h.find(needle)
                while at >= 0:
                    end = at + len(needle)
                    span = starts[at], ends[end - 1]
                    if (span not in found and _bounded(original, h, starts, at, end)
                            and not _ZERO_IN_NUMBER.search(original, *span)):
                        notes = []
                        left_out = [original[a:b] for a, b in omitted
                                    if a <= span[1] and span[0] <= b]
                        if any("{" in x for x in left_out):
                            notes.append(NOTE_PAGE_NUMBER)
                        if any("{" not in x for x in left_out):
                            notes.append(NOTE_OMITTED)
                        # found only by rewriting raised text inside the match
                        if level and any(
                                new and _SCRIPT.search(original, a, b) and a < span[1] and span[0] < b
                                for a, b, new in _edits(original, level, joined)[0]):
                            notes.append(NOTE_PLAIN)
                        if _JOINT in original[span[0]:span[1]]:
                            notes.append(NOTE_JOINT)
                        if (_SHY in original
                                and _NUMBER_JOINT.search(original, span[0], span[1])):
                            notes.append(NOTE_SPLIT_NUMBER)
                        found[span] = notes
                    at = h.find(needle, at + 1)
    return [(low, high, notes) for (low, high), notes in sorted(found.items())]


def _bounded(original: str, h: str, starts, at: int, end: int) -> bool:
    long = end - at >= 4
    if not (_starts_clean(h, at, long) and _ends_clean(h, end, long)):
        return False
    for space in (at - 1, end):
        if 0 <= space < len(h) and h[space] == " " and _splits(
                h, space, lambda: original[starts[space]] in _GROUP_SPACES):
            return False
    return True


def _occurrences(source: SourceText, index: int, needles) -> list:
    return _find_in(source.blocks[index].text, needles, source._cache, index)


# --------------------------------------------------------------- context --

_END_MARKS = ".!?\u2026\u3002\uff01\uff1f\u061f\u0964\u0589"
_CLOSING = "\"'\u2019\u201d\u00bb)\\]\u300d\u300f\uff09"
# note numbers that may stand between a full stop and the next sentence
_TRAILING = (f"(?:\\[[^\\]\\n]{{1,20}}\\]|[{_SUP_CHARS}]+"
             f"|{_RAISED}+[^{_RAISED}{_END}]*{_END})*")
_SENTENCE_END = re.compile(
    f"[.!?][{_CLOSING}]*{_TRAILING}"
    "(?=\\s+[\"'\u2018\u201c(\\[]?[A-Z\u00c0-\u00de])")
_ENDS_SENTENCE = re.compile(f"[{_END_MARKS}][{_CLOSING}]*{_TRAILING}\\s*$")
# A full stop after one of these may not end anything. So may one after any short
# capitalised word, a single letter or "...": when unsure, the sentence goes on.
_UNSURE_STOP = re.compile(
    r"(?:\.\.|\u2026|(?<![^\W\d_])(?:[A-Za-z]|[A-Z][A-Za-z]{0,3}|(?i:sen|rep|gov|lt|jr|sr|inc|ltd|"
    r"co|corp|mt|st|fig|figs|eq|eqs|no|nos|vol|vols|vs|cf|al|etc|approx|resp|ref|refs|sec|ch|pp|"
    r"dr|mr|mrs|ms|fr|rev|prof|col|gen|capt|sgt|maj|hon|art|dept|univ|assoc|proc|supp|suppl|"
    r"viz|eds|trans|spp|obs|prop|exper|max|min|est|incl|temp|bldg|mfg|intl|pres|supt|atty|"
    r"brig|ala|ariz|ark|calif|colo|conn|del|fla|ill|ind|kan|ky|mass|mich|minn|miss|mo|mont|"
    r"neb|nev|okla|ore|penn|tenn|tex|va|vt|wash|wis|wyo|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec|mon|tue|"
    r"tues|wed|thu|thur|thurs|fri|sat|sun|ave|blvd|messrs|bros|ca)))\.$")


# a caption set into the middle of a sentence: what follows may continue it
_CAPTION = r"(?:Figure|Fig\.|Table|Chart|Plate|Map|Photo)\s*\d+(?:\.\d+)*\s?[.:|]"
_CAPTION_BLOCK = re.compile(_CAPTION)
_CAPTION_INSIDE = re.compile(f"(?<=[^\\s.!?:])\\s+{_CAPTION}")
_ITEM = re.compile(r"(?:[-*\u2022\u2023\u25aa\u25e6\u2013]|\(?(?:\d{1,3}|[a-z]|[ivx]{1,4})[.)])\s")


def _unsure(text: str, at: int) -> bool:
    """True when the stop that ends at *at* may not end a sentence."""
    if text[at - 1:at] in ("!", "?"):
        word = re.search(r"([^\W\d_])[\w'\u2019-]*[!?]+$", text[max(0, at - 40):at])
        return bool(word) and word.group(1).isupper()       # "Yahoo! Inc."
    return _UNSURE_STOP.search(text, max(0, at - 12), at) is not None


def _sentence_cuts(text: str) -> list:
    """Where sentences surely begin and end inside a block."""
    cuts = [0]
    for found in _SENTENCE_END.finditer(text):
        if not _unsure(text, found.start() + 1):
            cuts.append(found.end())
    for caption in _CAPTION_INSIDE.finditer(text):
        # neither the caption's number nor its own end may cut the sentence
        later = bisect.bisect_right(cuts, caption.start())
        del cuts[later:later + (1 if "Fig." in caption.group() else 2)]
    cuts.append(len(text))
    return cuts


def _ends_sentence(text: str) -> bool:
    tail = text[-200:]
    found = _ENDS_SENTENCE.search(tail)
    return bool(found) and not _unsure(tail, found.start() + 1)


def _beside(source, index: int, step: int):
    """The block before (-1) or after (1), past any caption that interrupts.

    Returns (its position or None, whether a caption was passed over).
    """
    blocks, at, passed = source.blocks, index + step, False
    while (0 < at < len(blocks) - 1 and not blocks[at].is_heading
           and _CAPTION_BLOCK.match(blocks[at].text)
           and not blocks[at - 1].is_heading and not _ends_sentence(blocks[at - 1].text)):
        at, passed = at + step, True
    if not 0 <= at < len(blocks) or blocks[at].is_heading:
        return None, passed
    return at, passed


def _sure_start(source, index: int) -> bool:
    """True when the first words of a block surely begin a sentence."""
    block = source.blocks[index]
    first = re.search(f"[^\\s\"'\u2018\u201c(\\[{_RAISED}]", block.text)
    if first and (first.group().islower() or first.group().isdigit()):
        return False
    if not index or block.is_heading:
        return True
    before = source.blocks[index - 1]
    if before.page != block.page or _beside(source, index, -1)[1]:
        return False
    return before.is_heading or _ends_sentence(before.text)


def _cuts(source, index: int) -> list:
    if ("cuts", index) not in source._cache:
        source._cache["cuts", index] = _sentence_cuts(source.blocks[index].text)
    return source._cache["cuts", index]


def _neighbour(source, index: int, edge: int, step: int) -> str:
    """The sentence before (-1) or after (1) the offset *edge* of a block."""
    text, cuts = source.blocks[index].text, _cuts(source, index)
    if step < 0 and edge > 0:
        return _shown(text[cuts[bisect.bisect_left(cuts, edge) - 1]:edge].strip())
    if step > 0 and edge < len(text):
        return _shown(text[edge:cuts[bisect.bisect_right(cuts, edge)]].strip())
    other = _beside(source, index, step)[0]
    if other is None:
        return ""
    text, cuts = source.blocks[other].text, _cuts(source, other)
    return _shown((text[cuts[-2]:] if step < 0 else text[:cuts[1]]).strip())


def _is_item(block) -> bool:
    return not block.is_heading and (block.item or _ITEM.match(block.text) is not None)


def _lead(source, index: int) -> str:
    """The lines ending in a colon that introduce the list a block is in."""
    if not _is_item(source.blocks[index]):
        return ""
    leads, at = [], index - 1
    while at >= 0 and not source.blocks[at].is_heading:
        block = source.blocks[at]
        if _shown(block.text).rstrip().endswith(":"):
            leads.insert(0, _neighbour(source, at, len(block.text), -1))
        if not _is_item(block):
            break
        at -= 1
    return " ".join(leads)


def _context(source, index: int, low: int, high: int) -> tuple:
    """(passage around [low, high), surely whole sentences?, before, after)."""
    block = source.blocks[index]
    cuts = _cuts(source, index)
    start = cuts[bisect.bisect_right(cuts, low) - 1]
    end = cuts[bisect.bisect_left(cuts, high)]
    parts = [block.text[start:end].strip()]
    if block.is_heading:
        return _shown(parts[0]), False, "", ""
    sure_start = start > 0 or _sure_start(source, index)
    sure_end = end < len(block.text) or _ends_sentence(block.text)
    first, last = (index, start), (index, end)
    if not sure_start and (other := _beside(source, index, -1)[0]) is not None:
        parts.insert(0, source.blocks[other].text)
        first = other, 0
    if not sure_end and (other := _beside(source, index, 1)[0]) is not None:
        parts.append(source.blocks[other].text)
        last = other, len(source.blocks[other].text)
    lead = block.text[start:low]
    tail = block.text[high:end]
    whole = (sure_start and sure_end
             and not re.sub(f"[\\s\"'\u2018\u201c(\\[{_RAISED}]", "", lead)
             and re.fullmatch(f"[{_END_MARKS}{_CLOSING}\\s]*{_TRAILING}\\s*", tail) is not None)
    return (_shown(" ".join(parts)), whole, _neighbour(source, *first, -1),
            _neighbour(source, *last, 1))


def _same_marks(text: str, quote_kept: str) -> bool:
    return _fold_map(_shown(text), marks=False)[0] == quote_kept


def _doubts(source, page, text: str, low: int, high: int) -> list:
    notes = [NOTE_BROKEN] if page in source.broken else []
    if page in source.doubtful and re.search(
            f"[\\d{_SUP_CHARS}]", text[max(0, low - 2):high + 2]):
        notes.append(NOTE_UNPLACED)
    return notes


def _match(source, index, low, high, quote_kept, notes=()) -> Match:
    block = source.blocks[index]
    text = _shown(block.text[low:high])
    notes = list(notes) + _doubts(source, block.page, block.text, low, high)
    context, whole, before, after = _context(source, index, low, high)
    return Match(
        before=before, after=after, lead=_lead(source, index),
        same_marks=not notes and _same_marks(text, quote_kept),
        text=text, context=context,
        whole_sentence=whole and NOTE_BROKEN not in notes,
        heading_path=block.heading_path, page=block.page, block_index=index,
        start=low, end=high, continues=_number_continues(block.text, low, high),
        notes=notes)


def _page_joints(source) -> list:
    """(last block of a page, first block of the next), page numbers skipped."""
    if "joints" not in source._cache:
        words = [(i, b) for i, b in enumerate(source.blocks)
                 if b.page is not None and not b.text.strip(" -\u2013|.").isdigit()]
        source._cache["joints"] = [
            (i, j) for (i, a), (j, b) in zip(words, words[1:]) if b.page == a.page + 1]
    return source._cache["joints"]


def _across_pages(source, needles, quote_kept) -> list:
    out = []
    for i, j in _page_joints(source):
        first, second = source.blocks[i].text, source.blocks[j].text
        joint = _joint(first, second)
        whole = first + joint + second
        offset = len(first) + len(joint)
        for low, high, notes in _find_in(whole, needles, source._cache, ("page", i)):
            if not (low < len(first) and high > offset):
                continue
            text = _shown(whole[low:high])
            end = high - offset
            context = _shown(source.sentence(i, low, len(first)) + joint
                             + source.sentence(j, 0, end))
            notes = [*notes, NOTE_PAGE,
                     *_doubts(source, source.blocks[i].page, whole, low, high)]
            out.append(Match(
                before=_context(source, i, low, len(first))[2],
                after=_context(source, j, 0, end)[3], lead=_lead(source, i),
                same_marks=False, text=text, context=context,
                heading_path=source.blocks[i].heading_path, page=source.blocks[i].page,
                block_index=i, start=low, end=end, end_block=j,
                continues=_number_continues(whole, low, high), notes=notes))
    return out


def _find_exact(source, quote) -> list:
    needles = _needles(quote)
    if not needles:
        return []
    kept = _fold_map(quote, marks=False)[0]
    found = [_match(source, index, low, high, kept, notes)
             for index in range(len(source.blocks))
             for low, high, notes in _occurrences(source, index, needles)]
    return found or _across_pages(source, needles, kept)


def find_quote(source: SourceText, quote: str) -> list:
    """Every place *quote* appears as written, each inside one block."""
    found = _find_exact(source, quote)
    if not found and source.kind in ("md", "txt"):
        # The quote may have been copied with its Markdown marks still on.
        plain = _strip_inline(quote, set())
        if plain != quote:
            found = _find_exact(source, plain)
    if not found and " / " in quote:
        # Lines of verse written on one line.
        flat = re.sub(r" / (?=[\"'\u2018\u201c]?[^\W\d_a-z])", " ", quote)
        if flat != quote:
            found = _find_exact(source, flat)
            for match in found:
                match.same_marks = False
    if not found:
        first = re.search(r"\w", quote)
        if first and first.group().isalpha():
            at = first.start()
            other = quote[:at] + quote[at].swapcase() + quote[at + 1:]
            if other != quote:
                found = _find_exact(source, other)
                for match in found:
                    match.same_marks = False
                    match.notes.append(NOTE_CAPITAL)
    return found


_EDIT = re.compile(r"(\s*(?:\[[^\]\n]*\]|\.\s?\.\s?\.|\u2026)\s*)")


def _pieces(quote: str) -> list:
    """Unedited pieces of a quote as (words, open_left, open_right, first_letter).

    ``[t]he`` keeps its letter in the piece and accepts either case there; any
    other bracket or ellipsis splits the quote.
    """
    letter = re.compile(r"\[([^\W\d_])\](?=[^\W\d_])")
    marked: list[int] = []
    while True:
        found = letter.search(quote)
        if not found:
            break
        marked.append(found.start())
        quote = quote[:found.start()] + found.group(1) + quote[found.end():]
    out, offset = [], 0
    for number, part in enumerate(_EDIT.split(quote)):
        if number % 2 == 0:
            words = part.strip()
            if words:
                lead = len(part) - len(part.lstrip())
                out.append((words, offset + lead in marked))
        offset += len(part)
    return out


def too_many_pieces(quote: str) -> bool:
    """True when an edited quote has more pieces than are looked up."""
    return bool(_EDIT.search(quote)) and len(_pieces(quote)) > MAX_PIECES


def find_marked_quote(source: SourceText, quote: str) -> MarkedMatch | None:
    """A quote edited with "..." or "[...]": each piece exact, in order, nearby.

    Never an exact match: words were left out or changed.
    """
    if not _EDIT.search(quote):
        return None
    pieces = _pieces(quote)
    if not pieces or len(pieces) > MAX_PIECES:
        return None

    forms = []      # per piece: [(needles, how the source must be shaped)]
    for words, bracketed in pieces:
        variants = [words]
        if bracketed:
            variants.append(words[0].swapcase() + words[1:])
        forms.append([(_needles(v), _fold_map(v, marks=False)[0]) for v in variants])
    # a piece that is nowhere in the source ends the search at once
    for form in forms:
        if not any(needle in source.folded(index)[0] or _FEATURES.search(block.text)
                   or _JOINT in block.text or _SHY in block.text
                   for index, block in enumerate(source.blocks)
                   for needles, _shape in form for needle in needles):
            return None

    hits: dict = {}

    def earliest(number, index, after):
        """The first place in a block where a piece sits at or after *after*.

        Only the earliest matters: it leaves the most room for the next piece.
        """
        if (number, index) not in hits:
            hits[number, index] = sorted(
                ((end, start, notes, shape)
                 for needles, shape in forms[number]
                 for start, end, notes in _occurrences(source, index, needles)),
                key=lambda hit: hit[:2])
        for end, start, notes, shape in hits[number, index]:
            if start >= after:
                return _match(source, index, start, end, shape, notes), end
        return None

    failed: set = set()

    def extend(number, index, after):
        if number == len(pieces):
            return []
        if (number, index, after) in failed:
            return None
        places = [(index, after)]
        following = index + 1
        if following < len(source.blocks) and not (
                source.blocks[following].is_heading or source.blocks[index].is_heading):
            places.append((following, 0))
        for where, floor in places:
            found = earliest(number, where, floor)
            if found:
                rest = extend(number + 1, where, found[1])
                if rest is not None:
                    return [found[0]] + rest
        failed.add((number, index, after))
        return None

    for index in range(len(source.blocks)):
        if found := earliest(0, index, 0):
            first, end = found
            rest = extend(1, index, end)
            if rest is None:
                continue
            chain = [first] + rest
            omitted = []
            for left, right in zip(chain, chain[1:]):
                head = source.blocks[left.block_index].text
                if left.block_index == right.block_index:
                    gap = head[left.end:right.start]
                else:
                    gap = head[left.end:] + " " + source.blocks[right.block_index].text[:right.start]
                omitted.append(" ".join(gap.split()))
            context = " ".join(dict.fromkeys(p.context for p in chain))
            return MarkedMatch(chain, omitted, context, first.heading_path,
                               first.page, first.block_index)
    return None


def _bare(word: str, lower: bool = True) -> str:
    """A word without the punctuation around it."""
    word = re.sub(r"^[^\w]+|[^\w]+$", "", word) or word
    return word.casefold() if lower else word


def closest(source: SourceText, quote: str) -> Hint | None:
    """The passage most like *quote*, with word differences. A hint, not a match."""
    wanted = fold(quote).split()
    if not wanted:
        return None
    lowered = [_bare(w) for w in wanted]
    wanted_set = set(lowered)
    ranked = []
    for index in range(len(source.blocks)):
        words = source.folded(index)[0].split()
        shared = len(wanted_set & {_bare(w) for w in words})
        if shared:
            ranked.append((-shared, index))
    best = None
    for _shared, index in sorted(ranked)[:20]:
        originals = [w for w in source.blocks[index].text.split() if fold(w)]
        words = [fold(_shown(w)) for w in originals]
        matcher = difflib.SequenceMatcher(
            None, lowered, [_bare(w) for w in words], autojunk=False)
        runs = [r for r in matcher.get_matching_blocks() if r.size]
        common = sum(r.size for r in runs)
        if runs and (best is None or common > best[0]):
            best = (common, index, originals, words, max(runs, key=lambda r: r.size))
    if best is None or best[0] < max(1, (len(wanted) + 1) // 2):
        return None
    _common, index, originals, words, anchor = best
    low = max(0, anchor.b - anchor.a)
    window = words[max(0, low - 4):low + len(wanted) + 4]
    base = max(0, low - 4)
    runs = [r for r in difflib.SequenceMatcher(
        None, lowered, [_bare(w) for w in window], autojunk=False)
        .get_matching_blocks() if r.size]
    if not runs:
        return None
    first = base + max(0, runs[0].b - runs[0].a)
    last = base + min(len(window), runs[-1].b + runs[-1].size
                      + (len(wanted) - runs[-1].a - runs[-1].size))
    part = words[first:last]
    differences = [
        (op, " ".join(wanted[i1:i2]), " ".join(part[j1:j2]))
        for op, i1, i2, j1, j2 in difflib.SequenceMatcher(
            None, wanted, part, autojunk=False).get_opcodes()
        if op != "equal"]
    block = source.blocks[index]
    passage = " ".join(originals[first:last])
    if (differences and lowered == [_bare(w) for w in part]
            and [_bare(w, False) for w in wanted] != [_bare(w, False) for w in part]):
        differences = [("only capitals differ", " ".join(wanted), " ".join(part))]
    return Hint(_shown(passage), differences, block.heading_path, block.page, index)


# --------------------------------------------------------------- Markdown --

_TAGS = ("a|abbr|b|br|cite|code|del|div|em|i|ins|kbd|mark|p|q|s|small|span|strong|"
         "sub|sup|u|font|center|img|hr")
_INLINE_TAG = re.compile(rf"</?(?:{_TAGS})(?:\s[^<>]*)?/?>", re.IGNORECASE)
_LINK = re.compile(
    r"!?\[((?:[^\[\]]|\[[^\[\]]*\])*)\]"
    r"\(\s*<?(?:[^()\s<>]|\([^()\s]*\))*>?(?:\s+(?:\"[^\"]*\"|'[^']*'))?\s*\)")
_REFERENCE_LINK = re.compile(r"!?\[([^\[\]]+)\]\[([^\[\]]*)\]")
_SHORT_LINK = re.compile(r"(?<![\]!])\[([^\[\]]+)\](?![\[(:])")
_IMAGE = re.compile(r"!" + _LINK.pattern[2:] + r"|!\[[^\[\]]*\]\[[^\[\]]*\]")
_RAISED_TAG = re.compile(
    r"<(sup|sub)(?=[\s>])[^<>]*>((?:(?!<su[pb][\s>]).)*?)</\1\s*>", re.IGNORECASE)
_RAISED_SPAN = re.compile(
    r"<span(?=\s)[^<>]*?vertical-align\s*:\s*(super|sub)\b[^<>]*>([^<>]*)</span\s*>",
    re.IGNORECASE)
_STRUCK = re.compile(r"</?(?:del|s|strike)(?=[\s/>])[^<>]*>", re.IGNORECASE)
# emphasis on part of a word: "**un**safe" is the one word "unsafe"
_INSIDE_WORD = [re.compile(p) for p in (
    r"(?<![\w*\\])(\*{1,3})([^\W\d_]+)\1(?=[^\W\d_])",
    r"(?<=[^\W\d_])(\*{1,3})([^\W\d_]+)\1(?![\w*])")]
_ENTITY = re.compile(r"&(?:#\d+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]+);")
# Opening and closing marks must sit on the outside of words, so 2*3*4 and
# snake_case_name are left alone.
_EMPHASIS = [
    (mark,
     re.compile(rf"(?<![\w*_~\\]){re.escape(mark)}(?![\s{re.escape(mark[0])}])"),
     re.compile(rf"(?<![\s]){re.escape(mark)}(?![\w{re.escape(mark[0])}])"))
    for mark in ("***", "___", "**", "__", "*", "_")
]


def _unwrap(text: str, mark: str, opening, closing) -> str:
    """Remove paired *mark*: each opener with the first closer after it."""
    if mark not in text:
        return text
    openers = {m.start() for m in opening.finditer(text)}
    closers = {m.start() for m in closing.finditer(text)}
    drop, held = [], None
    for at in sorted(openers | closers):
        if held is not None and at in closers and at > held + len(mark):
            drop += [held, at]
            held = None
        elif held is None and at in openers:
            held = at
    out, last = [], 0
    for at in drop:
        out.append(text[last:at])
        last = at + len(mark)
    out.append(text[last:])
    return "".join(out)


def _strip_inline(text: str, labels: set) -> str:
    """Read past Markdown marks; keep the words inside them."""
    held: list[str] = []

    def hold(value: str) -> str:
        held.append(value)
        return f"\x00{len(held) - 1}\x00"

    text = text.replace("\x00", "")
    text = re.sub(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", lambda m: hold(m.group(2).strip()), text)
    text = re.sub(r"\\([!-/:-@\[-`{-~])", lambda m: hold(m.group(1)), text)
    # a footnote marker is dropped from a quote only with a note
    text = re.sub(r"\[\^[^\]\s]{1,20}\]", lambda m: hold(_RAISED + m.group() + _END), text)
    text = _IMAGE.sub("", text)             # alternative text is not on the page
    text = _STRUCK.sub("~~", text)
    text = _RAISED_TAG.sub(
        lambda m: _raised_text(m.group(1).lower(), _INLINE_TAG.sub("", m.group(2)), False), text)
    text = _RAISED_SPAN.sub(
        lambda m: _raised_text("sup" if m.group(1).lower() == "super" else "sub",
                               m.group(2), False), text)
    text = _LINK.sub(r"\1", text)
    text = _REFERENCE_LINK.sub(
        lambda m: m.group(1) if (m.group(2) or m.group(1)).casefold() in labels
        else m.group(0), text)
    text = _SHORT_LINK.sub(
        lambda m: m.group(1) if m.group(1).casefold() in labels else m.group(0), text)
    text = re.sub(r"<((?:https?|mailto):[^<>\s]+)>", r"\1", text)
    text = re.sub(r"<br\s*/?>", " ", text, flags=re.IGNORECASE)
    text = _INLINE_TAG.sub("", text)
    text = _ENTITY.sub(lambda m: hold(html.unescape(m.group(0)).translate(_OWN_MARKS)), text)
    text = re.sub(r"\*\*\*(?=[^\s*])([^*]{1,200})\*(?!\*)([^*]{1,200})\*\*", r"**\1\2**", text)
    for pattern in _INSIDE_WORD:
        text = pattern.sub(r"\2", text)
    before = None
    while before != text:
        before = text
        for mark, opening, closing in _EMPHASIS:
            text = _unwrap(text, mark, opening, closing)
    while "\x00" in text:
        text = re.sub(r"\x00(\d+)\x00", lambda m: held[int(m.group(1))], text)
    return text


def _joint(previous: str, line: str) -> str:
    """What goes between two wrapped lines."""
    tail = previous[-2:]
    if not tail or not line:
        return ""
    end, start = tail[-1], line[0]
    attached = len(tail) == 2 and not tail[0].isspace()
    if end == _SHY and len(tail) == 2 and tail[0].isalnum():
        return ""
    if (len(tail) == 2 and end in "-\u2010\u2011" and tail[0].isalnum() and start.isalnum()
            and not re.match(r"(?:and|or|to|nor)(?![\w-])", line)):
        # Between letters the hyphen may be the word's or the line break's, and
        # both readings are kept. Between digits it is always the text's own.
        return _SHY if tail[0].isalpha() and start.isalpha() else ""
    if attached and end in "\u2013\u2014\u2015" and start.isalnum():
        return ""                       # "word\u2014" / "word", "3.1\u2013" / "4.2"
    if previous.endswith("--") and len(previous) > 2 and not previous[-3].isspace():
        return ""
    if attached and end in ".," and tail[0].isdigit() and start.isdigit():
        return _SHY                     # "12," / "500": read both ways, with a note
    if end in "-\u2212\u2013" and tail[:-1] in ("", " ", "(", "[") and start.isdigit():
        return ""                       # "fell by -" / "5 degrees"
    if (_CJK.match(end) or end in _WIDE_PUNCT) and _CJK.match(start):
        return ""
    return " "


def _join_lines(lines) -> str:
    """Join wrapped lines, keeping a word broken at a line end in one piece."""
    pieces: list = []
    previous = ""
    for line in (part.strip() for part in lines):
        if not line:
            continue
        if previous:
            pieces.append(_joint(previous, line))
        pieces.append(line)
        previous = line
    return "".join(pieces)


# the two invisible marks used here; a source's own ("invisible times") separate
_OWN_MARKS = str.maketrans({_RAISED: " ", _END: " "})


def _squash(text: str) -> str:
    """Collapse ordinary whitespace, keeping no-break and thin spaces."""
    return re.sub(r"[ \t\r\n\f\v]+", " ", text).strip()


_ATX = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))??(?:[ \t]+#+)?[ \t]*$")
_SETEXT = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_RULE = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_QUOTE = re.compile(r"^ {0,3}((?:>[ \t]?)+)")
_LIST = re.compile(r"^[ \t]*(?:[-*+]|(\d{1,3})[.)])[ \t]+(.*)$")
_FOOTNOTE = re.compile(r"^ {0,3}\[\^[^\]]+\]:[ \t]*(.*)$")
_DEFINITION = re.compile(r"^ {0,3}\[([^\]^][^\]]*)\]:[ \t]*\S+(?:[ \t]+[\"'(].*)?$")
_CELL = re.compile(r"\s*:?-*:?\s*\Z")


def _is_delimiter(line: str) -> bool:
    """The "|---|:--|" row under a table header. Checked cell by cell."""
    cells = line.strip().removeprefix("|").removesuffix("|").split("|")
    return ("-" in cells[0] and all(_CELL.match(cell) for cell in cells))


_HIDDEN_MARKUP = re.compile(
    r"(?P<code>^ {0,3}(?P<fence>`{3,}|~{3,}).*?(?:^ {0,3}(?P=fence)[`~]*[ \t]*$|\Z)"
    r"|(?<!`)(?P<tick>`+)(?!`)(?:(?!\n[ \t]*\n).)+?(?<!`)(?P=tick)(?!`))"
    r"|(?P<comment><!--.*?(?:-->|\Z))"
    r"|(?P<script><(?P<tag>script|style)\b[^<>]*>.*?(?:</(?P=tag)\s*>|\Z))"
    r"|(?P<lone><(?:(?:area|base|br|col|embed|hr|img|input|link|meta|source|track|wbr)(?=\s)"
    r"(?=(?:(?:[^<>\"']|\"[^\"<>]*\"|'[^'<>]*')*?\shidden(?=[\s=/>])"
    r"|[^<>]*?\sstyle\s*=\s*[\"'][^\"'<>]*?(?:display\s*:\s*none|visibility\s*:\s*hidden)))"
    r"[^<>]*>"
    r"|[a-zA-Z][\w-]*(?=\s)(?=[^<>]*?(?:\shidden|display\s*:\s*none|visibility\s*:\s*hidden))"
    r"[^<>]*/>))"
    r"|(?P<flex><(?P<fb>[a-zA-Z][\w-]*)(?=\s)[^<>]*?display\s*:\s*(?:inline-)?(?:flex|grid)\b"
    r"[^<>]*>(?P<kids>.{0,5000}?)</(?P=fb)\s*>)"
    r"|(?P<boxed><(?P<box>[a-zA-Z][\w-]*)(?=\s)[^<>]*?display\s*:\s*(?:block|flex|grid|table|list-item)\b"
    r"[^<>]*>(?:(?P<inner>(?:(?!\n[ \t]*\n).){0,5000}?)</(?P=box)\s*>)?)"
    r"|(?P<shut><p(?=\s)"
    r"(?=(?:(?:[^<>\"']|\"[^\"<>]*\"|'[^'<>]*')*?\shidden(?=[\s=/>])"
    r"|[^<>]*?\sstyle\s*=\s*[\"'][^\"'<>]*?(?:display\s*:\s*none|visibility\s*:\s*hidden)))"
    r"[^<>]*>(?:(?!\n[ \t]*\n|</?(?:address|article|aside|blockquote|div|dl|h[1-6]|li|main|nav|ol|"
    r"p|section|table|ul)\b).){0,5000}(?:</p\s*>)?)"
    r"|(?P<hidden><(?P<name>[a-zA-Z][\w-]*)(?=\s)"
    r"(?=(?:(?:[^<>\"']|\"[^\"<>]*\"|'[^'<>]*')*?\shidden(?=[\s=/>])"
    r"|[^<>]*?\sstyle\s*=\s*[\"'][^\"'<>]*?(?:display\s*:\s*none|visibility\s*:\s*hidden)))"
    r"[^<>]*>"
    r"(?:(?:(?!\n[ \t]*\n).){0,5000}?</(?P=name)\s*>|[^\n]*))"
    r"|(?P<cell></?t[dh](?=[\s/>])[^<>]*>)"
    r"|(?P<block></?(?:address|article|aside|blockquote|dd|details|div|dl|dt|figcaption|"
    r"figure|footer|h[1-6]|header|hr|li|main|nav|ol|p|section|summary|table|tbody|"
    r"thead|tfoot|tr|ul|button|option|optgroup|select|label|legend|caption)(?=[\s/>])[^<>]*>)",
    re.DOTALL | re.MULTILINE | re.IGNORECASE)


def _drop_hidden_markup(text: str) -> str:
    """Outside code: remove what a reader never sees, and break at block tags."""
    def replace(m):
        if m.group("code") is not None:
            return m.group("code")
        lines = "\n" * m.group(0).count("\n")
        if m.group("block") is not None:
            return "\n\n" + lines
        if m.group("flex") is not None:             # each child is its own item
            return "\n\n" + re.sub(r"<[^<>]*>", "\n\n", m.group("kids")) + "\n\n" + lines
        if m.group("boxed") is not None:
            inner = m.group("inner")
            if inner is None:
                return "\n\n" + lines
            return "\n\n" + _HIDDEN_MARKUP.sub(replace, inner) + "\n\n"
        if m.group("shut") is not None:             # nothing of it is shown
            return "\n\n" + lines
        if m.group("cell") is not None:
            return " " + lines
        return lines or " "

    return _HIDDEN_MARKUP.sub(replace, text)


class _Headings:
    """The stack of headings that enclose whatever comes next."""

    def __init__(self):
        self.stack: list = []

    def path(self) -> tuple:
        return tuple(text for _level, text in self.stack)

    def add(self, blocks: list, level: int, text: str) -> None:
        while self.stack and self.stack[-1][0] >= level:
            self.stack.pop()
        if text:
            blocks.append(Block(text, self.path(), True, None, level,
                                f"{'#' * level} {text}"))
            self.stack.append((level, text))


def _markdown_blocks(text: str) -> list:
    text = text.translate(_OWN_MARKS)
    lines = _drop_hidden_markup(text.replace("\r\n", "\n").replace("\r", "\n")).split("\n")
    # long runs of spaces inside a line make some of the patterns below crawl
    # two or more spaces, or a tab, between two numbers divide columns
    lines = [_NUMBER_GAP.sub(" | ",
                    re.sub(r"(?<=\S)[ \t]{3,}", "  ", line)) for line in lines]
    labels = {m.group(1).casefold() for line in lines if (m := _DEFINITION.match(line))}
    blocks: list[Block] = []
    headings = _Headings()
    pending: list[str] = []
    kind, depth = "", 0
    fence = ""
    table = False

    listed = False      # inside a list, so an indented paragraph belongs to it

    def plain(value: str, *, raw: bool = False, item: bool = False) -> None:
        value = _squash(value if raw else _strip_inline(value, labels))
        if value.strip(" |"):
            blocks.append(Block(value, headings.path(), item=item))

    def flush() -> None:
        nonlocal kind
        if pending:
            lines_ = pending if kind == "code" else [
                line.rstrip().removesuffix("\\") for line in pending]    # hard breaks
            plain(_join_lines(lines_), raw=kind == "code", item=kind == "list")
            pending.clear()
        kind = ""

    start = 0
    if lines and lines[0].strip() == "---":
        for end in range(1, len(lines)):
            if lines[end].strip() in ("---", "..."):
                first = next((x for x in lines[1:end] if x.strip()), "")
                if not re.match(r"[\w .-]+:", first):
                    break
                for line in lines[1:end]:
                    plain(line)
                start = end + 1
                break

    for number in range(start, len(lines)):
        line = lines[number]
        level_of_quote = 0
        quoted = _QUOTE.match(line)
        if quoted:
            level_of_quote = quoted.group(1).count(">")
            line = line[quoted.end():]
        if fence:
            closing = _FENCE.match(line)
            if closing and closing.group(1).startswith(fence):
                flush()
                fence = ""
            elif line.strip():
                pending.append(line)
                kind = "code"
            else:
                flush()
            continue
        if not line.strip():
            flush()
            table = False
            continue
        if opened := _FENCE.match(line):
            flush()
            fence = opened.group(1)
            continue
        if heading := _ATX.match(line):
            flush()
            title = _squash(_strip_inline(heading.group(2) or "", labels))
            if level_of_quote:
                plain(heading.group(2) or "")
            else:
                headings.add(blocks, len(heading.group(1)), title)
            continue
        underline = _SETEXT.match(line)
        if underline and pending and kind == "para" and depth == level_of_quote == 0:
            title = _squash(_strip_inline(_join_lines(pending), labels))
            pending.clear()
            kind = ""
            headings.add(blocks, 1 if underline.group(1)[0] == "=" else 2, title)
            continue
        if _RULE.match(line):
            flush()
            continue
        following = lines[number + 1] if number + 1 < len(lines) else ""
        if (line.lstrip().startswith("|") or (table and "|" in line)
                or ("|" in line and "|" in following and _is_delimiter(following))):
            flush()
            table = True
            if not _is_delimiter(line):
                cells = re.split(r"(?<!\\)\|", line.strip().strip("|"))
                plain(" | ".join(cell.strip() for cell in cells))
            continue
        table = False
        item = _LIST.match(line)
        if item and not (pending and kind == "para" and item.group(1) not in (None, "1")):
            flush()
            pending.append(item.group(2))
            kind, depth, listed = "list", level_of_quote, True
            continue
        if note := _FOOTNOTE.match(line):
            flush()
            pending.append(note.group(1))
            kind, depth = "list", level_of_quote
            continue
        if _DEFINITION.match(line) and not pending:
            continue
        if pending and level_of_quote > depth:
            flush()
        if not pending:
            listed = listed and line[:2].isspace()
            kind, depth = "list" if listed else "para", level_of_quote
        pending.append(line)
    flush()
    return blocks


# ------------------------------------------------------------- plain text --

_BULLET = re.compile(r"[ \t]*[-*\u2022][ \t]")
# a wide gap inside a line divides columns; after a full stop it is only spacing
_NUMBER_GAP = re.compile(r"(?<=\d)(?:[ \t]{2,}|\t)[ \t]*(?=\d)")
_COLUMN_GAP = re.compile(r"(?<=[^\s.?!:])(?:[ \t]{3,}|\t)[ \t]*(?=\S)")


def _text_blocks(text: str) -> list:
    """A .txt file: paragraphs divided by blank lines, and no markup at all."""
    blocks: list[Block] = []
    pending: list[str] = []

    def flush():
        joined = _squash(_join_lines(pending))
        if joined:
            blocks.append(Block(joined))
        pending.clear()

    for line in text.translate(_OWN_MARKS).replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not line.strip():
            flush()
            continue
        if pending and _BULLET.match(line) and (
                _BULLET.match(pending[0]) or pending[-1].rstrip()[-1:] in ".:;!?"):
            flush()
        pending.append(_COLUMN_GAP.sub(" | ", _NUMBER_GAP.sub(" | ", line.strip())))
    flush()
    return blocks


# ------------------------------------------------------------------- HTML --

_STRUCK_TAGS = {"del", "s", "strike"}
_MATH_GROUPS = {"msup", "msub", "msubsup", "mfrac", "msqrt", "mroot", "mover", "munder",
                "munderover", "mmultiscripts"}
# separate items, though a paragraph may hold them
_ITEM_TAGS = {"button", "option", "optgroup", "select", "label", "legend", "summary",
              "dt", "dd", "td", "th", "caption"}
_BOX = re.compile(r"display:(?:block|flex|grid|table|list-item)")
_ROW_BOX = re.compile(r"display:(?:inline-)?(?:flex|grid)")
_VERSE_CLASS = re.compile(r"(?<![\w-])(?:v|verse|versenum|verse-num|vn|chapternum)(?![\w-])",
                          re.IGNORECASE)
_VERTICAL = re.compile(r"vertical-align:(super|sub)")
# classes a stylesheet commonly uses to raise or lower text
_RAISED_CLASS = re.compile(r"(?<![\w-])(sup|sub)(?:erscript|script)?(?![\w-])", re.IGNORECASE)
_BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "body", "caption", "dd", "details",
    "dialog", "div", "dl", "dt", "fieldset", "figcaption", "figure", "footer",
    "form", "header", "hr", "html", "li", "main", "nav", "ol", "p", "pre",
    "section", "summary", "table", "tbody", "tfoot", "thead", "tr", "ul",
}
_HIDDEN_TAGS = {"script", "style", "template", "noscript", "title", "head",
                "annotation", "annotation-xml"}
_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
              "meta", "source", "track", "wbr"}
_SUPERSCRIPT = str.maketrans("0123456789+-\u2212=()n",
                             "\u2070\u00b9\u00b2\u00b3\u2074\u2075\u2076\u2077\u2078\u2079"
                             "\u207a\u207b\u207b\u207c\u207d\u207e\u207f")
_SUBSCRIPT = str.maketrans("0123456789+-\u2212=()",
                           "\u2080\u2081\u2082\u2083\u2084\u2085\u2086\u2087\u2088\u2089"
                           "\u208a\u208b\u208b\u208c\u208d\u208e")
_ORDINAL = re.compile(r"st|nd|rd|th|er|e|\u00ae|\u2122|\u00a9|TM", re.IGNORECASE)
_NOTE_LINK = re.compile(r"#.*(?:note|fn|cite|ref)", re.IGNORECASE)
_NOTE_CLASS = re.compile(r"footnote|noteref|reference|\bfn\b", re.IGNORECASE)


class _HtmlBlocks(HTMLParser):
    """Collect the text a browser would show, split into blocks."""

    note_link = False

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[Block] = []
        self.headings = _Headings()
        self.parts: list[str] = []
        self.open: list[tuple] = []          # (tag, hides its content)
        self.hiding = 0
        self.names: dict = {}                # how many of each tag are open
        self.level = 0
        self.rows = 0
        self.raised: list | None = None      # [depth, "sup" or "sub", start, note, verse]
        self.math: list = []                 # [depth, tag, start, child starts]
        self.boxes: list = []                # (depth, its children are separate)
        self.item = False                    # the text being gathered is in a list
        self.struck: list = []

    def flush(self) -> None:
        text = _squash("".join(self.parts))
        self.parts.clear()
        self.raised = None
        self.math.clear()
        if self.level:
            self.headings.add(self.blocks, self.level, text)
        elif text.strip(" |"):
            self.blocks.append(Block(text.strip(" |"), self.headings.path(), item=self.item))
        self.item = False

    def break_here(self) -> None:
        if self.rows or self.level:
            self.parts.append(" ")
        else:
            self.flush()

    def _drop_from(self, position: int) -> None:
        for tag, hides in self.open[position:]:
            self.hiding -= hides
            self.names[tag] -= 1
        del self.open[position:]

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in _STRUCK_TAGS and not self.hiding:
            self.parts.append("~~")         # struck text stays marked
        values = {name: value or "" for name, value in attrs}
        style = values.get("style", "").replace(" ", "").casefold()
        hides = (tag in _HIDDEN_TAGS or "hidden" in values
                 or "display:none" in style or "visibility:hidden" in style)
        if tag == "body" or tag in _BLOCK_TAGS or re.fullmatch("h[1-6]", tag):
            if self.names.get("head") or self.names.get("title"):
                kept = [e for e in self.open if e[0] not in ("head", "title")]
                self._drop_from(0)
                for entry in kept:
                    self._push(*entry)
            while self.open and self.open[-1][0] == "p":
                self._drop_from(len(self.open) - 1)
        if self.math and len(self.open) == self.math[-1][0]:
            self.math[-1][3].append(len(self.parts))
        child = bool(self.boxes) and self.boxes[-1] == (len(self.open), True)
        if tag not in _VOID_TAGS:
            self._push(tag, hides)
        if self.hiding:
            return
        if tag not in _VOID_TAGS and (child or _BOX.search(style) or _ROW_BOX.search(style)):
            self.boxes.append((len(self.open), bool(_ROW_BOX.search(style))))
            self.break_here()
        if "line-through" in style and tag not in _VOID_TAGS:
            self.struck.append(len(self.open))
            self.parts.append("~~")
        classes = values.get("class", "")
        note = bool(_NOTE_CLASS.search(classes)
                    or (tag == "a" and _NOTE_LINK.match(values.get("href", ""))))
        vertical = _VERTICAL.search(style)
        named = _RAISED_CLASS.search(classes)
        kind = (tag if tag in ("sup", "sub")
                else {"super": "sup", "sub": "sub"}[vertical.group(1)] if vertical
                else named.group(1).lower() if named else None)
        if "pagenum" in classes and self.raised is None and tag not in _VOID_TAGS:
            self.raised = [len(self.open), "page", len(self.parts), False, False]
        if tag == "math" and values.get("display") == "block":
            self.parts.append(" ")      # a formula on its own line
        verse = bool(_VERSE_CLASS.search(classes))
        if (kind or verse) and self.raised is None and tag not in _VOID_TAGS:
            self.raised = [len(self.open), kind or "sup", len(self.parts),
                           note or self.note_link, verse and not kind]
        elif self.raised is not None and note:
            self.raised[3] = True
        if tag == "a":
            self.note_link = note
        if tag in _MATH_GROUPS:
            self.math.append([len(self.open), tag, len(self.parts), []])
        if re.fullmatch("h[1-6]", tag):
            self.flush()
            self.level = int(tag[1])
        elif tag == "tr":
            self.flush()
            self.rows += 1
        elif tag in ("td", "th"):
            if self.parts:
                self.parts.append(" | ")
        elif tag in _BLOCK_TAGS or tag in _ITEM_TAGS:
            self.break_here()
        elif tag == "br":
            self.parts.append(" ")

    def _push(self, tag: str, hides: bool) -> None:
        self.open.append((tag, hides))
        self.hiding += hides
        self.names[tag] = self.names.get(tag, 0) + 1

    def handle_startendtag(self, tag: str, attrs) -> None:
        if not self.hiding and (tag in _BLOCK_TAGS or tag == "br"):
            self.parts.append(" ") if tag == "br" else self.break_here()

    def handle_endtag(self, tag: str) -> None:
        was_hidden = self.hiding
        if self.names.get(tag):
            for position in range(len(self.open) - 1, -1, -1):
                if self.open[position][0] == tag:
                    self._drop_from(position)
                    break
        if was_hidden:
            return
        if tag == "a":
            self.note_link = False
        if tag in _STRUCK_TAGS:
            self.parts.append("~~")
        while self.struck and len(self.open) < self.struck[-1]:
            self.struck.pop()
            self.parts.append("~~")
        boxed = False
        while self.boxes and len(self.open) < self.boxes[-1][0]:
            self.boxes.pop()
            boxed = True
        while self.math and len(self.open) < self.math[-1][0]:
            self._close_math(*self.math.pop()[1:])
        if self.raised is not None and len(self.open) < self.raised[0]:
            _depth, kind, start, note, verse = self.raised
            self.raised = None
            content = "".join(self.parts[start:])
            if kind == "page":
                if re.fullmatch(r"\{[^}\n]{1,10}\}", content.strip()):
                    del self.parts[start:]
                    self.parts.append(_RAISED + content.strip() + _END)
            elif not verse or content.strip().isdigit():
                del self.parts[start:]
                self.parts.append(_raised_text(kind, content, note))
        if re.fullmatch("h[1-6]", tag):
            self.flush()
            self.level = 0
        elif tag == "tr":
            self.rows = max(0, self.rows - 1)
            self.flush()
        elif tag in _BLOCK_TAGS or tag in _ITEM_TAGS or boxed:
            self.break_here()

    def _close_math(self, tag: str, start: int, children: list) -> None:
        cuts = [*children, len(self.parts)]
        parts = ["".join(self.parts[a:b]).strip() for a, b in zip(cuts, cuts[1:])]
        if tag == "msqrt":
            made = "\u221a(" + "".join(self.parts[start:]).strip() + ")"
        elif tag == "mfrac" and len(parts) == 2:
            top, bottom = (p if re.fullmatch(r"\w+", p) else f"({p})" for p in parts)
            made = f"{top}/{bottom}"
            if "".join(self.parts[max(0, start - 1):start])[-1:].isdigit():
                made = " " + made
        elif tag == "msubsup" and len(parts) == 3:
            made = (parts[0] + _raised_text("sub", parts[1], False)
                    + _raised_text("sup", parts[2], False))
        elif tag in ("msup", "msub") and len(parts) == 2:
            made = parts[0] + _raised_text(tag[1:], parts[1], False)
        elif tag == "mroot" and len(parts) == 2:
            made = f"\u221a[{parts[1]}]({parts[0]})"
        elif tag in ("mover", "munder", "munderover", "mmultiscripts"):
            made = " " + " ".join(p for p in parts if p) + " "
        else:
            return
        del self.parts[start:]
        self.parts.append(made)

    def handle_data(self, data: str) -> None:
        if not self.hiding and not (self.math and data.isspace()):
            self.item = self.item or bool(self.names.get("li"))
            self.parts.append(data.translate(_OWN_MARKS))


def _raised_text(tag: str, content: str, note: bool) -> str:
    """Raised and lowered text stays visibly different from what it stands on."""
    value = content.strip()
    if not value:
        return content
    before = content[:len(content) - len(content.lstrip())]
    after = content[len(content.rstrip()):]
    if re.fullmatch("[0-9+\\-\u2212=()n]+", value) and (tag == "sup" or "n" not in value):
        made = value.translate(_SUPERSCRIPT if tag == "sup" else _SUBSCRIPT)
    elif re.fullmatch(r"\[[^\]\n]{1,20}\]", value):
        made = _RAISED + value + _END
    elif _ORDINAL.fullmatch(value) and tag == "sup":
        made = value                # 21st, a trade mark
    elif _RAISED in value:
        made = value
    else:
        made = _RAISED * (2 if note else 1) + ("^" if tag == "sup" else "_") + value + _END
    return before + made + after


def _html_blocks(text: str) -> list:
    parser = _HtmlBlocks()
    parser.feed(text)
    # An unfinished comment or tag at the end is not text a reader sees.
    tail = parser.rawdata
    if not tail.lstrip().startswith("<!"):
        parser.close()
    parser.flush()
    return parser.blocks


# -------------------------------------------------------------------- PDF --

_PAGE_XML = re.compile(r'<page number="(\d+)"(.*?)</page>', re.DOTALL)
_FONT_XML = re.compile(r'<fontspec id="(\d+)" size="(-?\d+)"')
_RUN_XML = re.compile(
    r'<text top="(-?\d+)" left="(-?\d+)" width="(-?\d+)" height="(-?\d+)" font="(\d+)"[^>]*>'
    r"(.*?)</text>", re.DOTALL)


def _run(program: str, *args) -> subprocess.CompletedProcess | None:
    found = shutil.which(program)
    if found is None:
        return None
    try:
        return subprocess.run([found, *args], capture_output=True, timeout=MAX_SECONDS,
                              check=False)
    except (OSError, subprocess.SubprocessError):
        return None


def _raised_runs(path: Path) -> dict | None:
    """{page: [(text before, raised text, text after, "sup" or "sub")]}, or None.

    pdftohtml gives every run of text its position and font size. A run that is
    smaller than its neighbour on the line and sits higher or lower is raised or
    lowered. None means that could not be asked.
    """
    done = _run("pdftohtml", "-xml", "-i", "-q", "-stdout", "-enc", "UTF-8", str(path.resolve()))
    if done is None or done.returncode != 0:
        return None
    xml = done.stdout.decode("utf-8", "replace")
    sizes = {font: int(size) for font, size in _FONT_XML.findall(xml)}
    pages: dict = {}
    for number, body in _PAGE_XML.findall(xml):
        runs = []
        for top, left, width, height, font, content in _RUN_XML.findall(body):
            words = "".join(html.unescape(re.sub(r"<[^>]*>", "", content)).split())
            if words:
                runs.append((int(top), int(left), int(width), int(height),
                             sizes.get(font, 0), words))
        found = pages.setdefault(int(number), [])
        for i, (top, left, width, height, size, words) in enumerate(runs):
            if len(words) > 12:
                continue
            for j in (i - 1, i + 1):
                if not 0 <= j < len(runs):
                    continue
                o_top, o_left, o_width, o_height, o_size, _other = runs[j]
                gap = left - (o_left + o_width) if j < i else o_left - (left + width)
                if (size > 0.85 * o_size or not -o_height <= gap <= o_height
                        or top >= o_top + o_height or o_top >= top + height):
                    continue
                shift = (top + height / 2) - (o_top + o_height / 2)
                if abs(shift) < 0.08 * o_height:
                    continue
                before = runs[i - 1][5][-12:] if i else ""
                after = runs[i + 1][5][:8] if i + 1 < len(runs) else ""
                found.append((before, words, after, "sup" if shift < 0 else "sub"))
                break
    return pages


def _mark_raised(text: str, runs: list) -> tuple:
    """(*text* with its raised runs marked, how many could not be placed)."""
    positions = [i for i, ch in enumerate(text) if not ch.isspace()]
    compact = "".join(text[i] for i in positions)
    edits, lost, cursor = [], 0, 0
    for before, words, after, kind in runs:
        place = -1
        for left, right in ((before, after), (before, ""), ("", after)):
            if not left and not right:
                continue
            key = left + words + right
            at = compact.find(key, max(0, cursor - len(left)))
            if at < 0 and compact.count(key) == 1:
                at = compact.find(key)
            if at >= 0:
                place = at + len(left)
                break
        if place < 0:
            lost += 1
            continue
        cursor = place + len(words)
        low, high = positions[place], positions[place + len(words) - 1] + 1
        edits.append((low, high, _raised_text(kind, text[low:high], False)))
    for low, high, made in sorted(set(edits), reverse=True):
        text = text[:low] + made + text[high:]
    return text, lost


def _restore_hyphens(text: str, raw: str) -> tuple:
    """(*text* with its line-end hyphens back, how many could not be placed).

    pdftotext joins a word broken at a line end and drops the hyphen. Its
    ``-raw`` output keeps every line as printed, but not always in the same
    order, so each break is looked for on the whole page and told apart by the
    words around it.
    """
    def bare(value: str) -> str:
        return re.sub(r"[\s\-\u2010]+", "", value)

    def shared(a: str, b: str) -> int:
        n = 0
        while n < len(a) and n < len(b) and a[n] == b[n]:
            n += 1
        return n

    lines = raw.split("\n")
    breaks, lost = [], 0
    for number, (line, following) in enumerate(zip(lines, lines[1:])):
        words, after = line.rstrip(), following.split()
        if not words or words[-1] not in "-\u2010\u2011" or not after:
            continue
        stem, earlier = words[:-1], lines[max(0, number - 3):number]
        alone = not stem.strip()        # a dash, or a minus, on a line of its own
        if alone:
            if not after[0][0].isdigit():
                continue
            while earlier and not earlier[-1].strip():
                earlier = earlier[:-1]
            if not earlier:
                lost += 1
                continue
            stem, earlier = earlier[-1].rstrip(), earlier[:-1]
        tokens, above = stem.split(), " ".join(earlier).split()
        left = tokens[-1]
        spaced = alone or stem != stem.rstrip()
        previous = (above + tokens[:-1] or [""])[-1]
        behind = [*after[1:], *" ".join(lines[number + 2:number + 4]).split()]
        breaks.append((left, spaced, words[-1], after[0], bare(previous),
                       bare(behind[0] if behind else ""),
                       bare(" ".join([*above, *tokens[:-1]]))[-60:], bare(" ".join(behind))[:60]))
    wanted: dict = {}
    for left, _spaced, _hyphen, right, *_rest in breaks:
        wanted[left, right] = wanted.get((left, right), 0) + 1
    claimed: set = set()
    cuts: dict = {}         # position: (end of what is replaced, the replacement)
    for left, spaced, hyphen, right, previous, following, before, after in breaks:
        # a word broken in two has nothing but the hyphen between its halves;
        # a sign or a dash that stands apart may have been left with a space
        between = (r"\s*[-\u2010\u2011]?\s*" if spaced or not left[-1].isalnum()
                   else r"(?:[-\u2010\u2011]\s*)?")
        places = {}
        for found in re.finditer(f"(?={re.escape(left)}({between}){re.escape(right)})", text):
            at = found.start()
            low, high = found.span(1)
            if low in claimed or (at and left[0].isalnum() and text[at - 1].isalnum()):
                continue
            back = shared(bare(text[max(0, at - 120):at])[::-1], before[::-1])
            ahead = high + len(right)
            forth = shared(bare(text[ahead:ahead + 120]), after)
            # the words on both sides must be the ones printed beside the break
            if back >= len(previous) and forth >= len(following):
                places[low] = (back + forth, high)
        best = max((score for score, _high in places.values()), default=0)
        likely = [low for low, (score, _high) in places.items() if score == best]
        if places and (len(likely) == 1 or len(places) <= wanted[left, right]):
            low = likely[0]
            claimed.add(low)
            high = places[low][1]
            if not re.search("[-\u2010\u2011]", text[low:high]):
                cuts[low] = (high, (" " if spaced else "") + hyphen + "\n")
        else:
            lost += 1
        wanted[left, right] -= 1
    out, done = [], 0
    for cut in sorted(cuts):
        high, made = cuts[cut]
        out.append(text[done:cut] + made)
        done = high
    out.append(text[done:])
    return "".join(out), lost


def _mark_columns(text: str, layout: str) -> str:
    """Write " | " where the printed page has a wide gap between two words."""
    for line in layout.split("\n"):
        cells = re.split(r"[ \t]{3,}", line.strip())
        for left, right in zip(cells, cells[1:]):
            if not left or left[-1] in ".?!:":
                continue
            first = r"[ \t]+".join(map(re.escape, left.split()[-2:]))
            second = r"[ \t]+".join(map(re.escape, right.split()[:2]))
            if first and second:
                text = re.sub(rf"(?<!\S)({first})(?:[ \t]+|[ \t]*\n[ \t]*)(?={second}(?!\S))",
                              r"\1 | ", text)
    return text


def _per_page(path: Path, mode: str) -> list:
    done = _run("pdftotext", mode, "-enc", "UTF-8", str(path.resolve()), "-")
    if done is None or done.returncode != 0:
        return []
    return done.stdout.decode("utf-8", "replace").split("\f")


def _unread_pages(listed, pages: list, total: int) -> list:
    """Pages with no text, or a picture and no more than a number or a header.

    *listed* is what ``pdfimages -list`` said, or None.
    """
    pictured = None
    if listed is not None and listed.returncode == 0:
        pictured = {int(m) for m in re.findall(rb"(?m)^\s*(\d+)\s", listed.stdout)}
    out = []
    for number in range(1, total + 1):
        words = pages[number - 1].split() if number <= len(pages) else []
        bare = all(re.fullmatch(r"[\W\d_]+|[ivxlc]+|(?i:page|of)", w) for w in words)
        if bare or (len(words) <= 6 and (pictured is None or number in pictured)):
            out.append(number)
    return out


def _page_list(pages: list) -> str:
    if len(pages) == 1:
        return f"page {pages[0]} has no readable text"
    names = ", ".join(map(str, pages[:-1][:20])) + f" and {pages[-1]}"
    return f"pages {names} have no readable text"


def _pdf_blocks(path: Path) -> tuple:
    """(blocks, what could not be read, pages whose raised text is unsure)."""
    advice = "Save the document's text as a UTF-8 .txt file and cite that instead."
    if shutil.which("pdftotext") is None:
        raise SourceError(f"cannot read {path.name}: the pdftotext program is not "
                          f"installed. {advice}")
    done = _run("pdftotext", "-enc", "UTF-8", str(path.resolve()), "-")
    if done is None:
        raise SourceError(f"cannot read {path.name}: pdftotext failed. {advice}")
    if done.returncode != 0:
        raise SourceError(f"cannot read {path.name}: pdftotext could not open it. {advice}")
    try:
        pages = done.stdout.decode("utf-8").split("\f")
    except UnicodeDecodeError as exc:
        raise SourceError(f"cannot read {path.name}: pdftotext failed "
                          f"({type(exc).__name__}). {advice}") from exc
    if pages and not pages[-1].strip():
        pages.pop()
    total = len(pages)
    # the other programs are independent of each other, so they run side by side
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=5)
    try:
        asked = [pool.submit(_run, "pdfinfo", str(path.resolve())),
                 pool.submit(_run, "pdfimages", "-list", str(path.resolve())),
                 pool.submit(_per_page, path, "-raw"),
                 pool.submit(_per_page, path, "-layout"),
                 pool.submit(_raised_runs, path)]
        info, pictures, printed, laid_out, raised = [job.result() for job in asked]
    finally:
        pool.shutdown(wait=False)
    if info is not None and (found := re.search(rb"(?m)^Pages:\s+(\d+)", info.stdout)):
        total = max(total, min(int(found.group(1)), 100_000))
    empty = _unread_pages(pictures, pages, total)
    unread = _page_list(empty) if empty else ""
    if b"Syntax Error" in done.stderr:
        unread = "; ".join(filter(None, [
            unread, "the PDF is damaged, so some of its text may not have been read"]))
    doubtful, broken = set(), set()
    blocks = []
    for page, content in enumerate(pages, 1):
        content = content.translate(_OWN_MARKS)
        if page <= len(printed):
            content, lost = _restore_hyphens(content, printed[page - 1])
            if lost:
                broken.add(page)
        else:
            broken.add(page)
        if page <= len(laid_out):
            content = _mark_columns(content, laid_out[page - 1])
        if raised is None:
            doubtful.add(page)
        elif raised.get(page):
            content, lost = _mark_raised(content, raised[page])
            if lost:
                doubtful.add(page)
        for paragraph in re.split(r"\n[ \t]*\n", content):
            joined = _squash(_join_lines(paragraph.split("\n")))
            if joined:
                blocks.append(Block(joined, (), False, page))
    return blocks, unread, frozenset(doubtful), frozenset(broken)


# ---------------------------------------------------------------- loading --

_KINDS = {".md": "md", ".txt": "txt", ".html": "html", ".htm": "html", ".pdf": "pdf"}


def from_text(text: str, kind: str = "md", *, path=None, sha256: str = "") -> SourceText:
    """Build a SourceText from a string already in memory."""
    reader = {"html": _html_blocks, "txt": _text_blocks}.get(kind, _markdown_blocks)
    return SourceText(path, kind, sha256, reader(text))


def stored_form(source: SourceText) -> dict:
    """What a ledger keeps of a source, enough to judge a quote without the file."""
    form = {
        "normalized_text": "\n".join(block.text for block in source.blocks),
        "headings": [[i, b.level] for i, b in enumerate(source.blocks) if b.is_heading],
        "source_kind": source.kind,
    }
    if any(block.item for block in source.blocks):
        form["items"] = [i for i, b in enumerate(source.blocks) if b.item]
    if any(block.page is not None for block in source.blocks):
        form["pages"] = [block.page for block in source.blocks]
    if source.unread:
        form["unread"] = source.unread
    if source.doubtful:
        form["doubtful_pages"] = sorted(source.doubtful)
    if source.broken:
        form["broken_pages"] = sorted(source.broken)
    return form


def from_stored(meta: dict, *, path=None) -> SourceText | None:
    """Rebuild a source from ledger metadata; None when no text was saved.

    Text saved without its headings (an older ledger) comes back as one block
    with ``structured`` False: words can be looked up in it, nothing more.
    """
    text = meta.get("normalized_text") if isinstance(meta, dict) else None
    if not isinstance(text, str):
        return None
    if "headings" not in meta:
        return SourceText(path, "txt", "", [Block(text)] if text else [], False)
    levels = dict((index, level) for index, level in meta["headings"])
    pages = meta.get("pages")
    headings, blocks = _Headings(), []
    for index, line in enumerate(text.split("\n")):
        page = pages[index] if pages else None
        if index in levels:
            headings.add(blocks, levels[index], line)
        else:
            blocks.append(Block(line, headings.path()))
        blocks[-1].page = page
    for index in meta.get("items", ()):
        blocks[index].item = True
    return SourceText(path, meta.get("source_kind", "txt"), "", blocks,
                      unread=meta.get("unread", ""),
                      doubtful=frozenset(meta.get("doubtful_pages", ())),
                      broken=frozenset(meta.get("broken_pages", ())))


class _TooSlow(BaseException):
    """Not an Exception, so no handler on the way out can swallow it."""


@contextlib.contextmanager
def _time_limit(seconds: float):
    """Stop a load that runs too long. Only the main thread can be interrupted."""
    if (not hasattr(signal, "setitimer")
            or threading.current_thread() is not threading.main_thread()):
        yield
        return

    def stop(_signal, _frame):
        raise _TooSlow

    previous = signal.signal(signal.SIGALRM, stop)
    waiting = signal.setitimer(signal.ITIMER_REAL, seconds)[0]
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, waiting)
        signal.signal(signal.SIGALRM, previous)


def load_source(path) -> SourceText:
    """Read a .md, .txt, .html, .htm or .pdf file, or raise SourceError."""
    path = Path(path)
    name = path.name[:200]
    kind = _KINDS.get(path.suffix.casefold())
    if kind is None:
        raise SourceError(f"unsupported source file extension {path.suffix[:20]!r} "
                          f"({name}); use .md, .txt, .html, .htm or .pdf")
    try:
        if path.stat().st_size > MAX_BYTES:
            raise SourceError(f"{name} is too large to read (over {MAX_BYTES:,} bytes). "
                              "Cite a smaller part of it as its own file.")
        raw = path.read_bytes()
    except (OSError, ValueError) as exc:
        why = getattr(exc, "strerror", None) or exc
        raise SourceError(f"cannot read {name}: {why}. "
                          "Check that the file exists and is readable.") from exc
    digest = hashlib.sha256(raw).hexdigest()
    unread, doubtful, broken = "", frozenset(), frozenset()
    try:
        with _time_limit(MAX_SECONDS):
            if kind == "pdf":
                blocks, unread, doubtful, broken = _pdf_blocks(path)
            else:
                try:
                    text = raw.decode("utf-8-sig")
                except UnicodeDecodeError as exc:
                    raise SourceError(f"cannot read {name}: it is not UTF-8 text. "
                                      "Save it as UTF-8 and try again.") from exc
                if "\x00" in text:
                    raise SourceError(f"cannot read {name}: it holds binary data. "
                                      "Save it as UTF-8 text and try again.")
                blocks = from_text(text, kind).blocks
    except _TooSlow:
        raise SourceError(f"{name} took too long to read. Save the part you cite as a "
                          "plain .txt file and cite that.") from None
    except (RecursionError, MemoryError, AssertionError, ValueError) as exc:
        raise SourceError(f"cannot read {name}: its structure could not be read "
                          f"({type(exc).__name__}). Save it as plain text.") from exc
    if not blocks:
        raise SourceError(f"{name} has no readable text. If it is a scan, "
                          "supply the text as a .txt file.")
    return SourceText(path, kind, digest, blocks, unread=unread, doubtful=doubtful,
                      broken=broken)
