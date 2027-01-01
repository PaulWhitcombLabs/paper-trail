"""What could be a source mention and was not read as a citation is held.

The reader clears only what it understands. This sweep looks at what is left of
a paragraph once the citations and quotations are taken out and holds anything
that could name a source. Two AI reviewers must both call a held item
"not_a_source" before the paper can pass.
"""
from __future__ import annotations

import re
import unicodedata

SUPERSCRIPTS = "\u2070\u00b9\u00b2\u00b3\u2074\u2075\u2076\u2077\u2078\u2079"

# Words that begin a sentence or name a part of a paper, not a person.
STOP = set("""a an the this that these those there here he she it they we i you his her their its our my
your in on at by of to for from with without as and but or nor so if when while after before during since
until although though because however moreover thus therefore also some many most much few more less one two
three four five six seven eight nine ten what which who whom whose where why how each every all no not only
yet both either neither such other another first second third finally indeed overall then now later earlier
is are was were be been do does did has have had can could may might must shall should will would let see
january february march april may june july august september october november december spring summer autumn
winter monday tuesday wednesday thursday friday saturday sunday figure fig table chapter section appendix
part introduction discussion method methods results conclusion summary abstract background note notes
about over under between among against within across through into onto near off out up down""".split())

_VERBS = (r"(?:argu\w+|writes?|wrote|written|shows?|showed|shown|claim(?:s|ed)?|contend(?:s|ed)?|"
          r"note[sd]?|says?|said|observe[sd]?|maintain(?:s|ed)?|finds?|found|suggest(?:s|ed)?|"
          r"demonstrate[sd]?|conclude[sd]?|report(?:s|ed)?|holds?|held|insist(?:s|ed)?|explain(?:s|ed)?|"
          r"believe[sd]?|thought|thinks|describe[sd]?|document(?:s|ed)?|estimate[sd]?|propose[sd]?)")
_WORKS = r"(?:study|studies|book|work|article|paper|report|account|survey|analysis|essay|history|research|data)"
# A reviewer pointing to a particular publication can use an entirely lower-case short name.
_PUBLICATION = re.compile(r"(?i)\b(?:the|this|that|its|their|his|her)\s+(?:[^\W\d_]+\s+){0,3}"
                          r"(?:pamphlet|bulletin|newsletter|leaflet|circular|newspaper|magazine|journal|gazette|"
                          r"handbook|manual|monograph|brochure|memoir|diary|catalogue|catalog|[^\W\d_]+\s+history)\b")
# What a reader may list after an author's name without naming anything else.
_REPORTING = re.compile(rf"{_VERBS}|{_WORKS}|(?:add|agree|call|count|measure|recommend|record|recount|state|test|warn)"
                        r"(?:s|e?d)?|puts?|sees?|saw|colleagues|co-?authors")
# The rest of a name that goes on: "Metal" + " Trades Council", "Board" + " of Trade".
_NAME_ON = re.compile(r"(?:\s+(?:(?:of|for|the|and|&|de|van|von)\s+)*[^\W\d_][\w'\u2019-]*)")
_WORD = re.compile(r"[^\W\d_](?:[\w'\u2019-]*[\w])?|(?:1[5-9]|20)\d\d(?![\w]|[.,]\d)")
_YEAR = re.compile(r"(?:1[5-9]|20)\d\d")
_IDENT = re.compile(r"(?i)\b(?:arxiv\b|doi\b|pmid\b|pmcid\b|isbn\b)|www\.|https?://|\b10\.\d{4,9}/")
_PAGE_ONLY = re.compile(r"(?i)^\(\s*(?:pp?|para|paras|ch|chap|sec)\.?\s*[\dxivl\u2013, -]+\)$")
_PAIRS = {")": "(", "]": "[", "}": "{"}


def reports(after: str) -> bool:
    """Do these words, right after a capitalised one, say that someone held a view?"""
    return bool(re.match(rf"(?:['\u2019]s\b|\s+et al\b|(?:\s+and\s+\w+)?\s+(?:also\s+|has\s+|have\s+|had\s+)?{_VERBS}\b)",
                         after))


def named(text: str, start: int, end: int) -> list[str]:
    """The years in text[start:end], and the capitalised words that read as someone or some work.

    A single capitalised word with nothing around it that attributes anything ("the
    Transformer relies on") is not one; a name with "as", "by" or a reporting verb,
    two capitalised words together, or a mention that is only that word, is.
    """
    words = [(start + m.start(), start + m.end(), re.sub(r"['\u2019]s$", "", m[0]), m[0])
             for m in re.finditer(r"[^\W_]+(?:['\u2019][^\W\d_]+)?", text[start:end])]
    out = []
    for i, (a, b, bare, word) in enumerate(words):
        if _YEAR.fullmatch(bare):
            out.append(bare)
        elif capital(bare):
            beside = any(0 <= j < len(words) and capital(words[j][2]) for j in (i - 1, i + 1))
            cued = word != bare or reports(text[b:]) or \
                re.search(r"(?i)\b(?:according to|as|by|see|in|following|consult)\s+(?:the\s+)?$", text[:a])
            if beside or cued or len(words) <= 2:
                out.append(bare)
    return out


def capital(word: str) -> bool:
    """A word that could be part of a name: capitalised, or in a script without capitals."""
    core = re.sub(r"^(?:al-|d['\u2019]|l['\u2019]|[\u02bf\u02be'\u2019])", "", word)
    if not core or word.lower() in STOP or core.lower() in STOP:
        return False
    return core[0].isupper() or unicodedata.category(core[0]) == "Lo"


def _brackets(mask: str):
    """(start, end) of every outermost bracketed group, and of every bracket with no partner."""
    groups, stack = [], []
    for i, c in enumerate(mask):
        if c in "([{":
            stack.append((c, i))
        elif c in _PAIRS:
            if stack and stack[-1][0] == _PAIRS[c]:
                _, start = stack.pop()
                if not stack:
                    groups.append((start, i + 1, True))
            else:
                # "a) first" in a list is not a broken bracket.
                if not re.search(r"(?:^|\s)[a-z0-9]{1,3}$", mask[:i]):
                    groups.append((max(0, i - 40), i + 1, False))
    groups += [(start, min(len(mask), start + 80), False) for _, start in stack]
    return groups


def sweep(text: str, covered: list, spans: list, known: list) -> list[tuple[int, int, str]]:
    """(start, end, why) for everything left in *text* that could name a source.

    *covered* are the stretches already read as citations or quotations, *spans*
    the sentences, and *known* the words of the sources each sentence cites.
    """
    mask = list(text)
    for a, b in covered:
        mask[a:b] = "\x00" * (b - a)
    mask = "".join(mask)
    out: list = []

    def sentence(at):
        return next((i for i, (a, b) in enumerate(spans) if a <= at < b), 0)

    def cited(at):
        return known[sentence(at)] if known else set()

    for a, b, closed in _brackets(mask):
        inside = mask[a:b]
        if not closed:
            out.append((a, b, "a bracket is not closed"))
            continue
        if _PAGE_ONLY.match(inside) and cited(a):
            continue
        words = [w for w in re.findall(r"[^\W\d_][\w'\u2019-]*", inside) if capital(w)]
        if re.search(r"\d", inside) or any(w.lower() not in cited(a) for w in words):
            out.append((a, b, "something in brackets that was not read as a citation"))
    for m in re.finditer(f"[{SUPERSCRIPTS}]+", mask):
        out.append((max(0, m.start() - 12), m.end(), "a raised number that was not read as a note"))
    for m in re.finditer(r"\\\w*(?:cite|ref)\w*\*?(?:\[[^\]]*\])*(?:\{[^}]*\})?", mask):
        out.append((m.start(), m.end(), "a citation command"))
    for m in _IDENT.finditer(mask):
        out.append((m.start(), min(len(mask), m.end() + 30), "an identifier or web address"))
    for m in re.finditer(r"[^\W\d_]+ v\.? [^\W\d_]+", mask):
        out.append((m.start(), m.end(), "a case name"))
    if re.match(r"\s*\d+[.)]?\s+[A-Z][\w'\u2019-]+,\s+[\"\u201c]?[A-Z]", mask):
        out.append((0, len(text), "reads like a note or a reference entry"))
    if re.match(r"\s*[\u2014\u2013]\s*\S", mask) or re.match(r"\s*--\s*\S", mask):
        out.append((0, len(text), "a line set off with a dash"))

    tokens = [(m.start(), m.end(), m[0]) for m in _WORD.finditer(mask)]

    def name(i):
        start, _, word = tokens[i]
        bare = re.sub(r"['\u2019]s$", "", word)
        return not _YEAR.fullmatch(word) and capital(bare) and bare.lower() not in cited(start)

    for i, (start, end, word) in enumerate(tokens):
        if _YEAR.fullmatch(word):
            near = [j for j in range(max(0, i - 5), min(len(tokens), i + 5))
                    if j != i and sentence(tokens[j][0]) == sentence(start) and name(j)]
            if near:
                out.append((min(start, tokens[near[0]][0]), max(end, tokens[near[-1]][1]),
                            "a capitalised name beside a year"))
        if not name(i):
            continue
        after = mask[end:end + 90]
        before = mask[max(0, start - 40):start]
        why, stop = "", _name_end(mask, end)          # the held words end with the name, or what cues it
        if m := re.match(rf"(?:['\u2019]s)?(?:\s+et al\b\.?)?(?:\s+(?:and|&)\s+[^\W\d_][\w'\u2019-]*)?"
                    rf"(?:\s*\x00+)?\s+(?:also\s+|has\s+|have\s+|had\s+)?{_VERBS}\b", after):
            why, stop = "a capitalised name beside a reporting verb", end + m.end()
        elif m := re.match(r"(?:\s+and\s+[^\W\d_]+)?\s+et al\b", after):
            why, stop = "a name with et al.", end + m.end()
        elif re.search(r"(?i)\b(?:according to|as|by|see|consult|following|cf\.|citing|quoted in)\s+(?:the\s+)?$",
                       before):
            why = "a capitalised name that could be a source"
        elif re.search(r"['\u2019]s$", word) and (m := re.match(rf"[^.!?]{{0,60}}?\b{_WORKS}\b", after)):
            why, stop = "someone's work", end + m.end()
        if why:
            out.append((start, stop, why))
    return merge(out)


def _name_end(mask: str, end: int) -> int:
    """Where a name whose first word ends at *end* stops: never past a citation or a full stop."""
    while (m := _NAME_ON.match(mask, end)) and capital(re.sub(r"['\u2019]s$", "", m[0].split()[-1])):
        end = m.end()
    return end


def merge(found: list) -> list[tuple[int, int, str]]:
    """One held item for stretches that overlap."""
    out: list = []
    for a, b, why in sorted(found):
        if out and a < out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b), out[-1][2])
        else:
            out.append((a, b, why))
    return out


def squash(text: str) -> str:
    """Words only, for telling whether anything but punctuation, case or spacing changed."""
    text = unicodedata.normalize("NFKD", str(text))
    text = "".join(c for c in text if unicodedata.category(c) not in ("Cf", "Mn"))
    return " ".join(re.findall(r"[^\W_]+", text.casefold()))


def clean(text) -> str:
    """One line with no control, line-break or invisible characters."""
    text = "".join(" " if unicodedata.category(c) in ("Cc", "Zl", "Zp") else c
                   for c in str(text) if unicodedata.category(c) != "Cf")
    return " ".join(text.split())


# ---- what a cited entry covers ----------------------------------------------

# Plain words that only join a citation to what it cites. Ignored only in lower case.
CONNECT = set("""see also cf compare p pp para paras ch chap sec ed eds et al ibid id n d vol no trans
fig table eq e g i qtd citing quoted cited after a an the and or of in on at by to for from with as""".split())
_PUBLISHER = re.compile(r"(?:[A-Z][\w'\u2019&-]*[:,]?\s+){0,3}(?:Press|Books|Publishers?|Publishing|Verlag|Editions)\b")


def entry_words(ref: dict) -> set:
    """The words of one reference entry that a mention of that work may use.

    Only what the lookup checks or a publisher's name: a second work named in an
    annotation is not part of the entry.
    """
    parts = list(ref["authors"]) + [ref["title"], str(ref["year"]), ref.get("venue") or "", ref.get("url") or "",
                                    ref.get("doi") or "", ref.get("arxiv") or "", ref.get("key") or ""]
    parts += _PUBLISHER.findall(ref["raw"])
    parts += re.findall(r"(?<!\d)(?!(?:1[5-9]|20)\d\d(?!\d))\d+", ref["raw"])     # volume, issue and pages
    return set(squash(" ".join(map(str, parts))).split())


def beyond_reporting(text: str, words: list) -> list:
    """What is left of *text*'s leftover() words once "found", "study" or an opening "For" is passed over."""
    opens = re.match(r"\W*([^\W_]+)\s", text)
    if words and opens and words[0] == opens[1] and opens[1].lower() in CONNECT:
        words = words[1:]
    return [w for w in words if not (w.islower() and _REPORTING.fullmatch(w))]


# Plain words for people and works that may open a sentence with a capital. None is a surname on its own.
_PLAIN = set("""critics economists historians scholars researchers scientists reviewers experts observers writers
authors studies findings results estimates evidence data recent previous similar newer older several various
certain further additional according research work works literature scholarship theory""".split())
# These are on the STOP list too, but "Winter argues" and "May found" name someone.
_NAMES_TOO = set("winter spring summer autumn march april may june august will".split())
# "bell hooks": a name its owner writes in lower case, two words that are not plain ones. It is
# looked for where the text attributes something, and in what was listed once the verb is taken off.
_PAIR = r"([^\W\d_]+\s+[^\W\d_]+?)(?:['\u2019]s?)?"
_SAID = rf"\s+(?:also\s+|has\s+|have\s+|had\s+)?{_VERBS}\b"
_SMALL_NAMES = [
    re.compile(rf"\b(?:as|by|and|that|author|critic|economist|historian|poet|scholar|writer)\s+{_PAIR}(?={_SAID})"),
    re.compile(rf"(?i:\baccording\s+to|\bin\s+the\s+words\s+of)\s+{_PAIR}(?![\w'\u2019])"),
    re.compile(rf"(?:^|[.!?]\s+){_PAIR}(?={_SAID}|['\u2019]|\s+\()"),          # a sentence that opens in lower case
]
_LISTED_PAIR = re.compile(rf"(?:(?i:according\s+to|as|by|and|for|from|in|like|of|see|to|with)\s+)?{_PAIR}"
                          rf"(?:{_SAID})?")


def _small_names(text: str, start: int, end: int) -> list:
    """The lower-case pairs of words in text[start:end] that read as someone's name."""
    pairs = [m[1] for r in _SMALL_NAMES for m in r.finditer(text) if m.start(1) < end and start < m.end(1)]
    listed = _LISTED_PAIR.fullmatch(text[start:end])
    pairs += [listed[1]] if listed else []
    return [p for p in pairs if p.islower() and not set(p.split()) & (STOP | _PLAIN)
            and not re.search(rf"\b(?:{_WORKS}|{_VERBS})\b", p)]


def names_outside(text: str, start: int, end: int, first: int, allowed: set, ordinary: set) -> list:
    """The words of text[start:end] that name something the cited entries, *allowed*, do not hold.

    For a phrase in a sentence whose own citation cleared: "they argue" and "a
    working paper" name nothing. A capital, a figure or an address does. The
    capital that opens the sentence, at *first*, counts unless the word is a plain
    one or the paper also writes it small (*ordinary*).
    """
    out = [m[0] for m in re.finditer(r"[^\W_]+(?:@|\.(?=[^\W\d_]{2}))[^\W_]+", text[start:end])]
    out += [m[0] for m in _PUBLICATION.finditer(text[start:end])]
    out += _small_names(text, start, end)
    for m in re.finditer(r"[^\W_]+(?:['\u2019][^\W\d_]+)?", text[start:end]):
        word = re.sub(r"['\u2019]s$", "", m[0])
        flat = squash(word)
        if not flat or all(f in allowed for f in flat.split()) or word == "I":
            continue
        if word.islower() and not any(c.isdigit() for c in word):
            continue
        after = text[start + m.end():]
        if start + m.start() == first and (len(word) == 1 or word[1:].islower()) and (
                flat in (STOP | _PLAIN) - _NAMES_TOO or flat in ordinary and word == m[0] and not reports(after)
                and re.match(r"\s+(?!(?:and|or)\b)[^\W\d_]", after)
                and not capital(re.match(r"\s+([^\W_]+)", after)[1])):
            continue
        out.append(word)
    return out


def leftover(text: str, allowed: set) -> list:
    """The words of *text* that neither the citation nor its entry accounts for.

    Nothing is excused: only plain linking words in lower case are passed over.
    """
    out = []
    for m in re.finditer(r"[^\W_]+(?:['\u2019][^\W\d_]+)?", text):
        word = re.sub(r"['\u2019]s$", "", m[0])
        flat = squash(word)
        if flat and not all(f in allowed for f in flat.split()) and not (word.islower() and flat in CONNECT):
            out.append(word)
    return out
