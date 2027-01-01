"""check-draft: every citation and quotation in draft.md must lead back to a note.

The draft is read with pandoc, so this check and `render` agree on what a citation is.
"""
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import unicodedata
from pathlib import Path

from .quotes import NEGATIONS
from .sources import KEY
from .state import UNSPACED

# Example lists would swallow "(@key)" and dollar maths sums of money; without the last,
# a ">" line straight after text would be a quotation that nothing sees.
READER = "markdown-example_lists-tex_math_dollars-blank_before_blockquote"
HINT = "pandoc not found. Install it (https://pandoc.org/installing.html) or `pip install pypandoc_binary`."


class CannotRun(Exception):
    pass


def find_pandoc():
    found = shutil.which("pandoc")
    if found:
        return found
    spec = importlib.util.find_spec("pypandoc")
    if spec and spec.origin:
        for name in ("pandoc", "pandoc.exe"):
            bundled = Path(spec.origin).parent / "files" / name
            if bundled.is_file():
                return str(bundled)
    raise CannotRun(HINT)


# Text whose brackets mean nothing: an escape, a comment, a fenced code block, a code span, a web address.
# Indented code is not here: it looks like the second paragraph of a list item, whose footnotes count.
NOT_BRACKETS = (r"\\.|<!--.*?-->|(?m:^) {0,3}(?P<f>`{3,}(?=[^`\n]*\n)|~{3,})[^\n]*\n.*?(?m:^) {0,3}(?P=f)|"
                r"(?<!`)(?P<c>`+)(?!`)(?:(?!\n[ \t]*\n).)+?(?<!`)(?P=c)(?!`)|<[^<>\s]+>|(?<=\])\([^()\s]*(?:\([^()\s]*\)[^()\s]*)*|"
                r"(?m:^) {0,3}\[(?!\^)[^]\n]+\]:[ \t]*\S+")
FOOTNOTE = re.compile(NOT_BRACKETS + r"|\^\[", re.S)
IN_FOOTNOTE = re.compile(NOT_BRACKETS + r"|\n[ \t]*\n|[][]", re.S)
CITATION_NEXT = re.compile(r"\[(?:[^][@]*[\s;])?-?@[\w{]")


def part_footnotes(text):
    """From 3.8.1 on, pandoc reads no footnote in ^[words][@key]. An empty comment between the two parts them."""
    out, start, at = [], 0, 0
    while opening := FOOTNOTE.search(text, at):
        at = opening.end()
        if opening[0] != "^[":
            continue
        depth = 0
        for mark in IN_FOOTNOTE.finditer(text, at - 1):
            if mark[0].isspace():
                break                       # a footnote ends with its paragraph
            depth += {"[": 1, "]": -1}.get(mark[0], 0)
            if not depth and mark[0] == "]":
                if CITATION_NEXT.match(text, mark.end()):
                    out.append(text[start:mark.end()] + "<!---->")
                    start = mark.end()
                at = mark.end()
                break
    return "".join(out) + text[start:]


def pandoc(args, text, cwd, sandbox=True):
    """Run pandoc; return (stdout, stderr). Sandboxed, it can read and fetch nothing it is not given."""
    if args[1].startswith(READER):
        text = part_footnotes(text)
    command = [find_pandoc(), *(["--sandbox"] if sandbox else []), *args]
    done = subprocess.run(command, input=text, cwd=cwd, capture_output=True, encoding="utf-8")
    if done.returncode:
        raise CannotRun(f"pandoc failed: {done.stderr.strip()}")
    return done.stdout, done.stderr


def read_text(path):
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as e:
        raise CannotRun(f"cannot read {path.name}: {e}") from e


def read_json(path):
    try:
        return json.loads(read_text(path))
    except ValueError as e:
        raise CannotRun(f"{path.name} is not valid JSON: {e}") from e


def load_sources(project):
    data = read_json(project / "sources.json")
    if not isinstance(data, list) or not all(isinstance(s, dict) and s.get("key") for s in data):
        raise CannotRun("sources.json must be a list of source records, each with a key")
    return data


def load_notes(project):
    notes, repeated = {}, []
    for path in sorted((project / "notes").glob("*.json")):
        data = read_json(path)
        if not isinstance(data, list) or not all(
                isinstance(n, dict) and {"id", "source", "quote"} <= n.keys() for n in data):
            raise CannotRun(f"{path.name} must be a list of notes with id, source and quote")
        for n in data:
            if n["id"] in notes:
                repeated.append(n["id"])
            notes[n["id"]] = n
    return notes, repeated


# ---- pandoc tree to flat text ------------------------------------------------
# Citations become \x00C<i>\x00, note comments \x00N<i>\x00 and <!--own--> \x00O0\x00 in each block's text.

MARK = re.compile("\x00([CNO])(\\d+)\x00")
OWN = re.compile(r"<!--\s*own\s*-->")
NOTE_COMMENT = re.compile(r"<!--\s*n\s*:(.*?)-->", re.S)
COMMENT = re.compile(r"<!--.*?-->", re.S)
BLOCKS = {"Para", "Plain", "Header", "BlockQuote", "LineBlock", "CodeBlock", "RawBlock",
          "DefinitionList"}


def stringify(inlines):
    out = []
    for x in inlines:
        t, c = x["t"], x.get("c")
        if t == "Str":
            out.append(c)
        elif t in ("Space", "SoftBreak", "LineBreak"):
            out.append(" ")
        elif t in ("Code", "Math"):
            out.append(c[1])
        elif t == "Quoted":
            out.append('"%s"' % stringify(c[1]))
        elif t in ("Link", "Image", "Span", "Cite"):
            out.append(stringify(c[1]))
        elif isinstance(c, list):
            out.append(stringify([i for i in c if isinstance(i, dict)]))
    return "".join(out)


class Draft:
    def __init__(self, tree):
        self.units = []     # {"kind", "text", "nested"}
        self.cites = []     # {"items": [...], "notes": None or [ids], "narrative": bool}
        self.comments = []  # note ids of each note comment
        self.code = []
        self.raw = []
        self.images = []
        self.footnotes = []  # {"first", "end": range of cites, "own", "text"}
        self.own = False    # an <!--own--> on its own line, waiting for its paragraph
        self.meta = tree.get("meta") or {}
        self.blocks(tree["blocks"], False)

    def blocks(self, node, nested):
        if isinstance(node, list):
            for child in node:
                self.blocks(child, nested)
            return
        if not isinstance(node, dict):
            return
        t, c = node.get("t"), node.get("c")
        if t not in BLOCKS:
            self.blocks(c, nested)
        elif t in ("Para", "Plain"):
            self.unit("other" if nested else "para", c, nested)
        elif t == "Header":
            self.unit("heading", c[2], nested)
        elif t in ("BlockQuote", "LineBlock"):
            unit = {"kind": "quote", "text": "", "nested": nested}
            self.units.append(unit)
            unit["text"] = self.quote_text(node)
        elif t == "CodeBlock":
            self.code.append(c[1])
        elif t == "RawBlock":
            text = self.raw_html(c)
            if "\x00O" in text and "\x00N" not in text:
                self.own = True
            else:
                self.units.append({"kind": "other", "text": text, "nested": nested})
        else:  # DefinitionList
            for term, definitions in c:
                self.unit("other", term, nested)
                self.blocks(definitions, True)

    def unit(self, kind, inlines, nested):
        unit = {"kind": kind, "text": "", "nested": nested, "cited": False}
        self.units.append(unit)
        before = len(self.cites)
        unit["text"] = self.inline(inlines)
        unit["cited"] = len(self.cites) > before
        unit["own"], self.own = self.own or "\x00O" in unit["text"], False

    def footnote(self, blocks):
        first, start, waiting, self.own = len(self.cites), len(self.units), self.own, False
        self.blocks(blocks, True)
        inside = self.units[start:]
        for unit in inside:
            unit["footnote"] = True
        self.footnotes.append({"first": first, "end": len(self.cites),
                               "own": any("\x00O" in u["text"] for u in inside),
                               "text": " ".join(MARK.sub("", u["text"]) for u in inside).strip()})
        self.own = waiting

    def quote_text(self, node):
        """All the words of a block quote or line block, as one string."""
        if isinstance(node, list):
            return " ".join(self.quote_text(n) for n in node).strip()
        if not isinstance(node, dict):
            return ""
        t, c = node.get("t"), node.get("c")
        if t in ("Para", "Plain"):
            return self.inline(c)
        if t == "Header":
            return self.inline(c[2])
        if t == "LineBlock":
            return " ".join(self.inline(line) for line in c)
        if t == "DefinitionList":
            return " ".join(f"{self.inline(term)} {self.quote_text(definitions)}" for term, definitions in c)
        if t == "CodeBlock":
            self.code.append(c[1])
            return ""
        if t == "RawBlock":
            return self.raw_html(c)
        return self.quote_text(c)

    def raw_html(self, c):
        fmt, text = c
        if not fmt.startswith("html") or COMMENT.sub("", text).strip():
            self.raw.append(text)
            return ""
        out = []
        if OWN.search(text):
            out.append("\x00O0\x00")
        for body in NOTE_COMMENT.findall(text):
            self.comments.append([i for i in re.split(r"[,\s]+", body) if i])
            out.append(f"\x00N{len(self.comments) - 1}\x00")
        return "".join(out)

    def inline(self, inlines):
        out = []
        for x in inlines:
            t, c = x["t"], x.get("c")
            if t == "Str":
                # LaTeX-style marks become curly quotes when rendered, so read them as such.
                out.append(c.replace("\x00", "").replace("``", "“").replace("''", "”"))
            elif t in ("Space", "SoftBreak", "LineBreak"):
                out.append(" ")
            elif t == "Code":
                self.code.append(c[1])
                out.append(" ")
            elif t == "Math":
                out.append(c[1])
            elif t == "RawInline":
                out.append(self.raw_html(c))
            elif t == "Cite":
                items = [{"key": i["citationId"], "prefix": stringify(i["citationPrefix"]),
                          "suffix": stringify(i["citationSuffix"])} for i in c[0]]
                self.cites.append({"items": items, "notes": None,
                                   "narrative": c[0][0]["citationMode"]["t"] == "AuthorInText"})
                out.append(f"\x00C{len(self.cites) - 1}\x00")
            elif t == "Note":
                out.append(self.footnote(c) or "")
            elif t in ("Link", "Image", "Span"):
                if t == "Image":
                    self.images.append(c[2][0])
                out.append(self.inline(c[1]))
            elif isinstance(c, list):
                out.append(self.inline([i for i in c if isinstance(i, dict)]))
        return "".join(out)


# ---- quotations --------------------------------------------------------------

CUT = re.compile(r"\[\s*(?:\.\s?\.\s?\.|…)\s*\]|…|\.\s?\.\s?\.\.?")


def normalise(s):
    """Whitespace, quote marks and dashes only. Hyphens inside words stay hyphens."""
    s = unicodedata.normalize("NFC", s).replace("\u00ad", "")
    s = re.sub("[‘’‚‛“”„‟«»\"′″「」『』｢｣〈〉《》‹›❝❞❛❜〝〞〟＂]", "'", s)
    s = re.sub(r"\s*(?:[‒–—―]|--+)\s*|\s+[-‐‑−]\s+", "—", s)
    s = re.sub("[‐‑−]", "-", s)
    return " ".join(s.split())


def whole_words(text, start, end, fragment):
    """True when text[start:end] does not begin or end in the middle of a word or number."""
    def joined(inner, outer, beyond):
        if not inner.isalnum() or UNSPACED.match(inner) or UNSPACED.match(outer):
            return False
        if outer.isalnum():
            return True
        if outer and outer in "'-":
            return beyond.isalnum()
        return outer in (".", ",") and inner.isdigit() and beyond.isdigit()

    def at(i):
        return text[i] if 0 <= i < len(text) else " "

    return not (joined(fragment[0], at(start - 1), at(start - 2))
                or joined(fragment[-1], at(end), at(end + 1)))


def fragments(quote):
    parts = (normalise(p).rstrip(" .,;:。、，") for p in CUT.split(quote))
    return [p for p in parts if p]


# "[T]he" for "the": one bracketed letter opening a word may differ from the source in case only.
CASE_CHANGE = re.compile(r"(?<!\w)\\\[([^\W\d_])\\\]")


def pattern(fragment):
    def either(m):
        letter = m[1]
        return rf"(?:\[{letter}\]|[{letter.lower()}{letter.upper()}])"

    return re.compile(CASE_CHANGE.sub(either, re.escape(fragment)))


def locate(quote, source):
    """Find the quoted fragments, in order, in the note's quote; [...] may cut on either side.
    Returns the joined source text and each fragment's (start, end) in it, or None."""
    segments = [normalise(s) for s in CUT.split(source)]
    offsets = [sum(len(s) + 3 for s in segments[:i]) for i in range(len(segments))]
    spans, index, position = [], 0, 0
    for fragment in fragments(quote):
        wanted = pattern(fragment)
        while index < len(segments):
            segment = segments[index]
            m = wanted.search(segment, position)
            while m and not whole_words(segment, m.start(), m.end(), m[0]):
                m = wanted.search(segment, m.start() + 1)
            if m:
                position = m.end()
                spans.append((offsets[index] + m.start(), offsets[index] + m.end()))
                break
            index, position = index + 1, 0
        else:
            return None
    return (" … ".join(segments), spans) if spans else None


LIMITING = (NEGATIONS - {"t"}) | set("""
    nobody nothing nowhere few fewer little hardly scarcely barely seldom rarely least
    refuse refuses refused deny denies denied denying fail fails failed failing
    reject rejects rejected forbade forbidden prevented opposed doubt doubts doubted
    unless except only merely if until although though lest
    some sometimes many most mostly often usually generally largely partly partially almost nearly
    may might could would should probably possibly perhaps allegedly reportedly supposedly
    apparently seemingly claimed alleged rumoured rumored false untrue
""".split())
MIN_PIECE = 3       # words a fragment needs when a cut joins it to another
# A limit on what was just quoted, when the source goes straight on to it (within the same sentence).
LIMIT_AFTER = re.compile(r"""[\s,;:—()'-]*(?:(?:but|and|or|though)\b[\s,;:—]*)?"""
                         r"(only|unless|except|if|until|provided|not|never|nor)\b", re.I)


def first_word_in(text, wanted):
    for word in re.findall(r"[\w']+", text):
        word = word.strip("'").lower()
        if word in wanted or word.endswith("n't"):
            return word
    return None


def word_count(text):
    text = CUT.sub(" ", text)
    spaced = UNSPACED.sub(" ", text).split()
    return sum(any(ch.isalnum() for ch in w) for w in spaced) + len(UNSPACED.findall(text))


def left_out(text, spans, cut):
    """Source words a quotation leaves out: from the start of its first sentence and, when it
    has a [...], in the gaps and to the end of its last sentence."""
    bounds = sentences(text, [], [])
    start = max(a for a, _ in bounds if a <= spans[0][0])
    out = [text[start:spans[0][0]]]
    if cut:
        end = min(b for _, b in bounds if b >= spans[-1][1])
        out += [text[a[1]:b[0]] for a, b in zip(spans, spans[1:])] + [text[spans[-1][1]:end]]
    return " | ".join(out)


def verbatim(words, source):
    """Where the quotation stands in the note's quote exactly as written, cuts and all."""
    whole = normalise(words).rstrip(" .,;:。、，")
    text = normalise(source)
    m = pattern(whole).search(text)
    while m and not whole_words(text, m.start(), m.end(), m[0]):
        m = pattern(whole).search(text, m.start() + 1)
    return (text, [m.span()]) if whole and m else None


def quote_problem(words, source):
    """(found in this note, what is wrong, what the reader should check)."""
    exact = verbatim(words, source)
    found = exact or locate(words, source)
    if not found:
        return False, None, None
    cut = not exact and bool(CUT.search(words))
    if not cut:
        word = first_word_in(left_out(*found, False), (NEGATIONS - {"t"}))
        if word:
            return True, None, f"the note's sentence has '{word}' before the quoted words: \"{words[:60]}\""
        text, spans = found
        after = LIMIT_AFTER.match(text, spans[-1][1])
        return True, None, after and (f"the note's quote goes on with '{after[1].lower()}' just after the "
                                      f'quoted words: "{words[:60]}"')
    pieces = fragments(words)
    if len(pieces) > 1 and min(map(word_count, pieces)) < MIN_PIECE:
        return True, f'each piece joined by a [...] cut needs at least three words: "{words[:60]}"', None
    word = first_word_in(left_out(*found, True), LIMITING)
    if word:
        return True, (f"a [...] cut drops a negation or limiting word ('{word}') from the note's "
                      f'quote: "{words[:60]}"'), None
    return True, None, f'cut quotation, check what was left out: "{words[:60]}"'


def spelling_hint(words, quoted):
    """How to write a quotation that differs from its note only in ways scholars often use."""
    bare = CUT.sub(" ", words)
    if re.search(r"\[\s*sic\b", bare, re.I):
        return "leave [sic] out; say it outside the quotation marks"
    if re.search(r"\[[^\]]{2,}\]", bare):
        return "put an inserted name or word outside the quotation marks"
    if any(locate(words.casefold(), q.casefold()) for q in quoted):
        return "write a changed capital in brackets, as in [T]he"
    return None


TITLE_CUES = {"in", "essay", "article", "book", "chapter", "titled", "entitled", "pamphlet",
              "report", "poem", "called", "see"}
SAYING = set("""say says said saying write writes wrote writing state states stated declare declares
    declared claim claims claimed argue argues argued admit admits admitted insist insists insisted
    remark remarks remarked observe observes observed noted assert asserts asserted conclude
    concludes concluded replied told adds added announced reported recalled explained confessed
    warned proclaimed testified""".split())


def short_title_hint(words, titles):
    """Two or three words that open a recorded title are probably its short title."""
    quoted = normalise(words).rstrip(" .,;:").casefold()
    if word_count(quoted) not in (2, 3):
        return ""
    for title in titles:
        if any(t.startswith(quoted + " ") for t in (title, re.sub(r"^(a|an|the) ", "", title))):
            return "; if this is a work's short title, add short_title to its record to allow it"
    return ""


def is_lead_in(text):
    """One unfinished sentence, such as "Thompson finds that", introducing what follows."""
    plain = " ".join(MARK.sub("", text).split())
    return bool(plain) and not re.search(r"[.?!。！？][\"'”’」』)\]]*$", plain) \
        and len(sentences(text, find_quotes(text)[0], [])) == 1


def as_speech(before, words, after):
    """Is a quotation that matches a work's title being used as something said or written?"""
    lead = re.findall(r"[\w']+", before.lower())[-3:]
    if lead and lead[-1] in TITLE_CUES:
        return False
    if SAYING & set(lead):
        return True
    closed = words.rstrip().endswith((",", "!", "?")) or after.lstrip().startswith(",")
    return closed and bool(SAYING & set(re.findall(r"[\w']+", after.lower())[:3]))


# ---- headings that would be taken for the source list ------------------------

_LIST_NAME = (r"(?:(?:select(?:ed)?|primary|secondary|archival|additional)\s+)*"
              r"(?:references?(?:\s+list)?|bibliography|works\s+(?:cited|consulted)|literature\s+cited|"
              r"sources?(?:\s+(?:cited|consulted|list))?|(?:further|suggested)\s+reading(?:\s+list)?|"
              r"(?:end|foot)?notes|citations)")
SOURCE_LIST = re.compile(rf"(?:(?:\d+|[ivxl]+)\.?\s+)?{_LIST_NAME}(?:\s+(?:and|&)\s+{_LIST_NAME})*", re.I)


# ---- citations typed by hand ---------------------------------------------------

YEAR = r"(?:1[5-9]|20)\d\d[a-z]?"
NAME = r"[A-ZÀ-Þ][\w'’-]+"
PAGE_REF = r"(?:pp?\.\s*)?\d+(?:\s*[-–]+\s*\d+)?"
AUTHOR_YEAR = re.compile(
    rf"\((?:(?:see also|see|cf\.|e\.g\.,?)\s+)?(?P<name>(?:[A-Z]\.\s*)*(?:(?:van|von|de|del|da|la|le)\s+)?{NAME}"
    rf"(?:\s*(?:,|&|\band\b)\s*(?:[A-Z]\.\s*)*{NAME})*(?:\s+et\s+al\.?)?),?\s+{YEAR}(?:\s*[,:]\s*{PAGE_REF})?"
    rf"\s*(?=[);])")
DATE_WORDS = set("""January February March April May June July August September October November
    December Spring Summer Autumn Fall Winter Easter Christmas Since In Circa After Before By From
    Until Early Late Mid During Around About Born Died Reprint Reprinted Published Revised Founded
    Census AD BC""".split())
TYPED = [re.compile(p) for p in (
    r"(?i)\b(?:ibid|ibidem|op\.\s*cit|loc\.\s*cit)\b\.?",
    rf"\([^()]*[,:]\s*{YEAR}\)\s*,\s*{PAGE_REF}",
    rf"\([A-ZÀ-Þ][^()\d]*:\s*[A-ZÀ-Þ][^()\d]*,\s*{YEAR}\)",
    rf"\(\s*{YEAR}\)\s*:\s*\d+",
    r"(?<![\w.])pp?\.\s*\d+",
)]


def typed_citations(text, families):
    """Things that read as references but that no [@key] produced."""
    found = [m[0] for m in AUTHOR_YEAR.finditer(text) if m["name"].split()[0] not in DATE_WORDS]
    found += [m[0] for pattern_ in TYPED for m in pattern_.finditer(text)]
    if families:
        names = "|".join(re.escape(f) for f in sorted(families))
        for p in (rf"\b(?:{names})(?:['’]s)?\s*\(\s*(?:{YEAR}|\d{{1,3}})\s*\)",
                  rf"\((?:{names})(?:\s+(?:and|&)\s+{NAME}|\s+et al\.)?,?\s+\d{{1,3}}(?:[-–]\d+)?\)"):
            found += [m[0] for m in re.finditer(p, text)]
    return found


def title_forms(sources):
    """Each work's title, its part before the colon and its short title, as quoted."""
    titles = set()
    for s in sources:
        title = str(s.get("title") or "")
        for form in (title, title.split(":")[0], str(s.get("short_title") or "")):
            titles.add(normalise(form).rstrip(" .,;:").casefold())
    return titles - {""}


def single_closer(text, start):
    """Where the single quotation opened at `start` closes. An apostrophe after a plural
    ("workers' union") looks like a close, so prefer one followed by punctuation, else the last."""
    last = None
    for i in range(start + 1, len(text)):
        c, before, after = text[i], text[i - 1], text[i + 1:i + 2]
        if c in "'’" and not before.isspace() and not after.isalnum():
            last = i
            if after == "" or after in ".,;:!?)]\x00":
                break
        elif c in "'‘" and before.isspace() and after.strip() and last is not None:
            break
    return last


def find_quotes(text):
    """Outermost quotations as (start, end, words), and whether a mark is left unpaired."""
    found, unbalanced, i = [], False, 0
    pairs = {"“": "”", "«": "»", "„": "“”", '"': '"', "»": "«", "”": "”", "‚": "‘’", "‛": "’",
             "‹": "›", "›": "‹", "「": "」", "『": "』", "｢": "｣", "《": "》", "〈": "〉", "❝": "❞",
             "❛": "❜", "〝": "〞〟", "＂": "＂"}
    while i < len(text):
        c, end = text[i], None
        opens = i == 0 or text[i - 1].isspace() or text[i - 1] in "([{—–-/,:;\x00"
        if c in pairs:
            depth = 0
            for j in range(i + 1, len(text)):
                if text[j] in pairs[c]:
                    if not depth:
                        end = j
                        break
                    depth -= 1
                elif text[j] == c and c not in pairs[c] and c not in "»›":
                    depth += 1
            # A straight mark with a space on its inner side is nested or astray, not a pair.
            unbalanced |= end is None or (c == '"' and (text[i + 1].isspace() or text[end - 1].isspace()))
        elif (c in "'‘" and opens and text[i + 1:i + 2].strip()
              and not re.match(r"\d\ds?\b", text[i + 1:])):
            end = single_closer(text, i)
            unbalanced |= c == "‘" and end is None
        if end is None:
            i += 1
        else:
            found.append((i, end + 1, MARK.sub("", text[i + 1:end])))
            i = end + 1
    return found, unbalanced


ABBREVIATIONS = {"p", "pp", "dr", "mr", "mrs", "ms", "st", "gen", "col", "capt", "lt", "sgt", "sen",
                 "rep", "gov", "rev", "prof", "hon", "vs", "v", "cf", "e.g", "i.e", "jr", "sr",
                 "co", "inc", "no", "vol", "ch", "u.s", "c", "ca", "fig", "mt", "ft"}


def sentences(text, quotes, cites):
    """Split into sentences; returns (start, end) pairs over `text`."""
    inside = [False] * len(text)
    for start, end, _ in quotes:
        inside[start:end] = [True] * (end - start)
    closed = {end for _, end, words in quotes if words.rstrip().endswith((".", "?", "!", "。", "！", "？"))}
    breaks = [0]
    for i in range(1, len(text) + 1):
        if i not in closed:
            if inside[i - 1] or text[i - 1] not in ".?!。！？":
                continue
            word = re.search(r"([\w.]*)\.$", text[max(0, i - 12):i])
            if word and (word[1].lower() in ABBREVIATIONS or (len(word[1]) == 1 and word[1].isupper())):
                continue
        j = i + len(re.match(r"[)\]]*", text[i:])[0])
        # Citations after the full stop belong to the sentence before it, unless they open the next.
        while True:
            m = re.match("\\s*\x00([CNO])(\\d+)\x00", text[j:])
            if not m or (m[1] == "C" and cites[int(m[2])]["narrative"]):
                break
            j += m.end()
        ended = text[i - 1] in "。！？" or (i > 1 and text[i - 2] in "。！？")
        if ended or re.match("\\s+(?:[A-Z\"“‘'(\\[\\dÀ-Þ]|\x00C)", text[j:]):
            breaks.append(j)
    breaks.append(len(text))
    return list(zip(breaks, breaks[1:]))


def carrier(text, start, end, lo, hi, cites):
    """The citation a quotation rests on, from those in its own sentence text[lo:hi]."""
    spots = [(m.start(), int(m[2])) for m in MARK.finditer(text) if m[1] == "C" and lo <= m.start() < hi]
    before = [i for at, i in spots if at < start]
    after = [i for at, i in spots if at >= end]
    if before and cites[before[-1]]["narrative"] and cites[before[-1]]["items"][0]["suffix"]:
        return before[-1]
    if after:
        return after[0]
    return before[-1] if before else None


# ---- pages (always the printed page) -----------------------------------------

NUMBER = r"(?:[A-Z]?\d+(?:n\d+|[a-z])?|[ivxlcdm]+)(?!\w)"
SPAN = rf"{NUMBER}(?:\s*[-–—]+\s*{NUMBER})?"
PAGES = rf"({SPAN}(?:\s*(?:,|&|\band\b)\s*(?:pp?\.\s*)?{SPAN})*)"
EMPHASIS = re.compile(r",?\s*\(?emphasis (?:added|mine|in (?:the )?original)\)?$")


def roman(s):
    values = dict(zip("ivxlcdm", (1, 5, 10, 50, 100, 500, 1000)))
    return sum(-values[a] if values[a] < values.get(b, 0) else values[a] for a, b in zip(s, s[1:] + " "))


def intervals(pages):
    """'47, 145-9' -> [('a', 47, 47), ('a', 145, 149)]; None when unreadable."""
    out = []
    for part in re.split(r"\s*(?:,|&|\band\b)\s*", str(pages).strip()):
        ends = [e for e in re.split(r"\s*[-–—]+\s*", re.sub(r"^pp?\.\s*", "", part)) if e]
        if len(ends) == 2 and ends[0].isdigit() and ends[1].isdigit() and len(ends[1]) < len(ends[0]):
            ends[1] = ends[0][:-len(ends[1])] + ends[1]
        values = []
        for e in ends:
            digits = re.fullmatch(r"(\d+)(?:n\d+)?", e)
            if digits:
                values.append(("a", int(digits[1])))
            elif re.fullmatch("[ivxlcdm]+", e.lower()):
                values.append(("r", roman(e.lower())))
            else:
                values.append(("s:" + e.lower(), 0))
        if len(values) not in (1, 2) or values[0][0] != values[-1][0] or values[0][1] > values[-1][1]:
            return None
        out.append((values[0][0], values[0][1], values[-1][1]))
    return out


def agree(a, b):
    """Same numbering, and one range lies inside the other."""
    return a[0] == b[0] and ((a[1] <= b[1] and b[2] <= a[2]) or (b[1] <= a[1] and a[2] <= b[2]))


def cited_text(suffix):
    """A citation's suffix without the comma, braces and remarks on emphasis."""
    text = " ".join(suffix.split()).strip(" ,")
    braced = re.fullmatch(r"\{([^{}]*)\}", text)
    return EMPHASIS.sub("", braced[1].strip() if braced else text).strip(" ,")


def locators_cited(text, locators):
    """The note locators that together make up the whole of `text`, or None."""
    rest, used = normalise(text), set()
    while rest:
        for loc in sorted(locators, key=len, reverse=True):
            m = re.match(re.escape(loc) + r"(?:$|\s*(?:,|&|\band\b)\s*)", rest)
            if m:
                used.add(loc)
                rest = rest[m.end():]
                break
        else:
            return None
    return used


def check_pages(item, notes, report, warn):
    """Every page or locator in the citation must be that of a note named for it, and the reverse.
    `notes` are the notes named for this citation that belong to this item's source."""
    key = item["key"]
    if re.search(r"\d", item["prefix"]):
        report(f"@{key}: a number before the citation is not checked: '{item['prefix']}'")
    text = cited_text(item["suffix"])
    paged = [n for n in notes if n.get("page") not in (None, "")]
    located = {normalise(str(n["locator"])): n for n in notes
               if n not in paged and n.get("locator")}
    if not text:
        for n in paged:
            report(f"@{key}: no page cited, but note {n['id']} is on page {n['page']}")
        for loc, n in located.items():
            warn(f"@{key}: note {n['id']} is at {loc}, which is not cited")
        return
    used = locators_cited(text, located)
    if used is not None:
        for loc, n in located.items():
            if loc not in used:
                report(f"@{key}: note {n['id']} is at {loc}, which is not cited")
        for n in paged:
            report(f"@{key}: cites '{text}', but note {n['id']} is on page {n['page']}")
        return
    if located:
        report(f"@{key}: '{text}' is not the locator of the named note(s): {', '.join(located)}")
        return
    m = re.fullmatch(rf"(?:(?:pp?|pages?)(?:\.\s*|\s+))?{PAGES}", text)
    cited = m and intervals(m[1])
    if not cited:
        report(f"@{key}: cannot understand '{text}' as a page or locator")
        return
    noted = []
    for n in notes:
        if n not in paged:
            report(f"@{key}: cites page {text}, but note {n['id']} has no page")
            continue
        own = intervals(n["page"]) or []
        noted += own
        if not own or not all(any(agree(a, b) for b in cited) for a in own):
            report(f"@{key}: cites page {text}, but note {n['id']} is on page {n['page']}")
    for span in cited:
        shown = span[1] if span[1] == span[2] else f"{span[1]}-{span[2]}"
        same = [i for i in noted if i[0] == span[0]]
        if paged and not any(agree(span, i) for i in noted):
            report(f"@{key}: no named note is on cited page {shown}")
        elif same and (span[1] < min(i[1] for i in same) or span[2] > max(i[2] for i in same)):
            report(f"@{key}: cited pages {shown} run beyond the pages of the named notes")


# ---- the check ---------------------------------------------------------------

def attach_notes(doc):
    """Give each citation the note comment just after it; returns the comments used."""
    used = set()
    for unit in doc.units:
        for m in re.finditer("\x00C(\\d+)\x00(?=(?:[\\s.,;:!?\"'”’)\\]]|\x00O0\x00)*\x00N(\\d+)\x00)", unit["text"]):
            doc.cites[int(m[1])]["notes"] = doc.comments[int(m[2])]
            used.add(int(m[2]))
    return used


NOTE_ID = r"(?<![\w/-])[^\W\d_][\w-]*-n\d+(?![\w-])"


def read_document(project):
    """Read the same paragraphs and citations for both draft and argument checks."""
    source = read_text(project / "draft.md")
    tree, _ = pandoc(["-f", READER + "-smart", "-t", "json"], source, project)
    return source, Draft(json.loads(tree))


def check(project):
    findings, warnings = [], []

    def add(bucket, where, message):
        entry = {"where": where, "message": message}
        if entry not in bucket:
            bucket.append(entry)

    sources = load_sources(project)
    keys = {s["key"] for s in sources}
    titles = title_forms(sources)
    families = {str(a["family"]) for s in sources for a in s.get("authors") or []
                if isinstance(a, dict) and a.get("family")}
    notes, repeated = load_notes(project)
    for i in repeated:
        add(findings, "notes", f"note id {i} is used more than once")
    source, doc = read_document(project)

    if doc.meta:
        add(findings, "draft.md", "draft.md has a metadata block; remove it "
                                  "(title and style come from paper.json)")
    for text in doc.raw:
        add(findings, "draft.md", f"raw HTML or TeX is not checked and not allowed: {text[:60]!r}")
    for target in doc.images:
        add(findings, "draft.md", f"an image is not allowed, it loads a file or address: {target[:60]!r}")
    if re.search(r"\[\^[^\]\s]*\]", COMMENT.sub("", source)):
        add(findings, "draft.md", "a [^1] footnote is not allowed: write a discursive footnote inline "
                                  "as ^[...]; render makes the citation notes")
    for text in doc.code:
        quoted, _ = find_quotes(text)
        if re.search(r"(?<![\w.])-?@[\w{]", text) or any(len(q.split()) >= 5 for _, _, q in quoted):
            add(findings, "draft.md", "citation or quotation inside code is not checked "
                                      f"(indented text counts as code): {text.strip()[:60]!r}")
        else:
            add(warnings, "draft.md", f"code was not checked: {text.strip()[:60]!r}")
    if not any(MARK.sub("", u["text"]).strip() for u in doc.units) and not doc.code:
        add(findings, "draft.md", "the draft has no text")

    used = attach_notes(doc)
    for i, ids in enumerate(doc.comments):
        if i not in used:
            add(findings, "draft.md", f"note comment {', '.join(ids)} is not right after a citation")

    cited_notes = set()
    for note_ in doc.footnotes:
        cited = any(doc.cites[i]["notes"] for i in range(note_["first"], note_["end"]))
        if not cited and not note_["own"]:
            add(findings, "draft.md", "a footnote needs an [@key] citation with its note comment, or "
                                      f"<!--own-->: {note_['text'][:60]!r}")

    context = {"doc": doc, "keys": keys, "titles": titles, "families": families, "notes": notes,
               "cited": set()}
    body = [u for u in doc.units if not u.get("footnote")]
    later = {id(u): body[i + 1:i + 3] for i, u in enumerate(body)}
    for unit in doc.units:
        check_unit(unit, later.get(id(unit), []), context,
                   lambda where, message: add(findings, where, message),
                   lambda where, message: add(warnings, where, message))
    cited_notes = context["cited"]

    outline = project / "outline.md"
    if not outline.is_file():
        add(findings, "outline.md", "outline.md is missing")
    else:
        words = read_text(outline)
        for i in re.findall(NOTE_ID, words):
            prefix = i.rsplit("-n", 1)[0]
            looks_like_a_key = prefix in keys or (KEY.fullmatch(prefix)
                                                  and re.search(r"-(?:\d{4}|nd)(?:-|$)", prefix))
            if i not in notes and looks_like_a_key:
                add(findings, "outline.md", f"outline names note {i}, which does not exist")
        # The drafter's lists of gaps and counter-evidence name notes the outline does not use.
        used = re.sub(r"(?ms)^#{1,6}[ \t]*(?:\d+(?:[.)]|(?=[ \t]))[ \t]*)?(?:\*\*)?(?:Gaps|Against the thesis):?(?:\*\*)?:?[ \t]*$.*?(?=^#{1,6}[ \t]|\Z)", "", words)
        dropped = [i for i in dict.fromkeys(re.findall(NOTE_ID, used)) if i in notes and i not in cited_notes]
        if dropped:
            add(warnings, "outline.md",
                f"the outline uses these notes but the draft never cites them: {', '.join(dropped)}")
    for i, n in sorted(notes.items()):
        if n.get("bears_on") in ("contradicts", "complicates") and i not in cited_notes:
            add(warnings, "notes", f"note {i} {n['bears_on']} the thesis but the draft never cites it")
    return findings, warnings


def check_unit(unit, later, context, finding, warning):
    doc, keys, titles, notes, cited_notes = (context[k] for k in ("doc", "keys", "titles", "notes",
                                                                  "cited"))
    text = unit["text"]
    following = later[0]["text"] if later else ""
    plain = " ".join(MARK.sub("", text).split())
    where = "draft.md: " + (plain if len(plain) <= 70 else plain[:67] + "...")

    def report(message):
        finding(where, message)

    literal = MARK.sub(lambda m: m[0] if m[1] == "C" else "", text)
    if (re.search(r"(?<![\w.+/-])@|\[\^?@|-@|<!--", literal)
            or any(re.search(rf"(?<![\w/-]){re.escape(k)}(?![\w-])", literal) for k in keys)):
        report("something here looks like a citation but cannot be read as one")
    if "^[" in literal:
        report("a footnote here cannot be read and would print as ^[...]; put a space or a word after it")
    for m in re.finditer("\\[[^\\]\x00]*\x00C(\\d+)\x00", text):
        if doc.cites[int(m[1])]["narrative"]:
            report("cannot read a bracketed citation here; check the brackets")

    here = [int(m[2]) for m in MARK.finditer(text) if m[1] == "C"]
    for index in here:
        cite = doc.cites[index]
        ids = cite["notes"] or []
        cited_keys = {i["key"] for i in cite["items"]}
        names = ", ".join("@" + i["key"] for i in cite["items"])
        if not ids:
            report(f"{names}: no note comment right after the citation")
        for i in ids:
            if i not in notes:
                report(f"note {i} does not exist")
                continue
            cited_notes.add(i)
            if notes[i]["source"] not in cited_keys:
                report(f"note {i} belongs to {notes[i]['source']}, not to {names}")
        for item in cite["items"]:
            key = item["key"]
            if "@" in item["prefix"] + item["suffix"]:
                report(f"cannot read all of the citation of @{key}")
            if key not in keys:
                report(f"@{key} is not in sources.json")
                continue
            own = [notes[i] for i in ids if i in notes and notes[i]["source"] == key]
            if ids and not own:
                report(f"no note from @{key} is named for its citation")
            elif own:
                check_pages(item, own, report, lambda message: warning(where, message))

    def check_quote(words, index, before="", after="", block=False, as_title=False):
        if not fragments(words):
            return
        title = normalise(words).rstrip(" .,;:").casefold() in titles
        if (title or as_title) and not block and not as_speech(before, words, after):
            return
        count = word_count(words)
        if index is None:
            if count >= 5 or title:
                report(f'quotation with no citation in its sentence: "{words[:60]}"')
            else:
                warning(where, f'short quotation with no citation in its sentence: "{words}"'
                               + short_title_hint(words, titles))
            return
        ids = doc.cites[index]["notes"] or []
        quoted = [notes[i]["quote"] for i in ids if i in notes]
        results = [r for r in (quote_problem(words, q) for q in quoted) if r[0]]
        for _, problem, check in results:
            if not problem:
                if check:
                    warning(where, check)
                return
        if results:
            report(results[0][1] + short_title_hint(words, titles))
            return
        hint = spelling_hint(words, quoted)
        message = (f"quotation does not match the words of its note(s) {', '.join(ids) or '(none)'}: "
                   f'"{words[:60]}"')
        if hint:
            report(f"{message}; {hint}" + short_title_hint(words, titles))
        elif count <= 3 and not block and not CUT.search(words):
            warning(where, f'short quoted phrase that is not in its note: "{words}"'
                           + short_title_hint(words, titles))
        else:
            report(message)

    if SOURCE_LIST.fullmatch(plain.strip(" *_:.")):
        report(f"'{plain}' reads as a source list, and render writes the source list itself; use a "
               "heading that says what the section argues, or drop it")

    if unit["kind"] == "quote":
        words = MARK.sub("", text).strip().rstrip("—– ")
        marked, _ = find_quotes(words)
        if len(marked) == 1 and marked[0][0] == 0 and marked[0][1] >= len(words) - 1:
            words = marked[0][2]
        index = here[-1] if here else None
        after = re.match("[\\s(]*\x00C(\\d+)\x00", following)
        if index is None and after and not doc.cites[int(after[1])]["narrative"]:
            index = int(after[1])  # the citation that follows a block quote directly
        check_quote(words, index, block=True)
    else:
        quotes, unbalanced = find_quotes(text)
        if unbalanced:
            report("unbalanced quotation mark, so quotations here cannot be checked")
        spans = sentences(text, quotes, doc.cites)
        for start, end, words in quotes:
            lo, hi = next(s for s in spans if s[0] <= start < s[1])
            check_quote(words, carrier(text, start, end, lo, max(hi, end), doc.cites),
                        MARK.sub(" ", text[lo:start]), MARK.sub(" ", text[end:max(hi, end)]),
                        as_title=text[start] in "《〈")  # these brackets mark titles
        masked = text
        for start, end, _ in reversed(quotes):
            masked = masked[:start + 1] + "q" + masked[end - 1:]
        for typed in typed_citations(MARK.sub(" ", masked), context["families"]):
            report(f'looks like a citation typed by hand, which nothing checks: "{typed}"; '
                   "cite with [@key]")
    for index in here:
        for item in doc.cites[index]["items"]:
            for part in (item["prefix"], item["suffix"]):
                for _, _, words in find_quotes(part)[0]:
                    check_quote(words, index)

    if unit["kind"] == "para" and not unit["nested"] and not unit["cited"] and plain:
        introduced = bool(later) and later[0]["kind"] == "quote" and is_lead_in(text) and (
            "\x00C" in later[0]["text"]
            or (len(later) > 1 and re.match("[\\s(]*\x00C", later[1]["text"])))
        if introduced:
            pass    # the block quotation it leads into carries the citation
        elif unit["own"]:
            warning(where, "no citation; marked as the author's own reasoning")
        else:
            report("paragraph has no citation: cite it, or mark it <!--own--> if it is the author's "
                   "own reasoning or a link between points")


def add_parser(sub):
    p = sub.add_parser("check-draft", help="check every citation and quotation in draft.md")
    p.add_argument("--project", default=".")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=run)


def run(args):
    try:
        findings, warnings = check(Path(args.project))
    except (CannotRun, OSError) as e:
        if args.json:
            print(json.dumps({"check": "check-draft", "ok": False, "error": str(e)}))
        else:
            print(f"check-draft cannot run: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({"check": "check-draft", "ok": not findings, "findings": findings,
                          "warnings": warnings}, ensure_ascii=False, indent=2))
    else:
        for label, entries in (("FAIL", findings), ("warn", warnings)):
            for e in entries:
                print(f"{label}  {e['where']}: {e['message']}")
        print(f"check-draft: {len(findings)} finding(s), {len(warnings)} warning(s)")
    return 1 if findings else 0
