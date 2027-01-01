"""add-source and pages: get a source's text on disk, one item per physical page."""

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
from collections import Counter
from datetime import date
from html.parser import HTMLParser
from pathlib import Path

from . import quotes

TYPE_FIELDS = {"conference": ("issued", "event", "event_place", "event_date"),
               "preprint": ("issued", "version"),
               "speech": ("issued", "event", "event_place", "genre")}
TYPES = ("book", "chapter", "article", "thesis", "report", "webpage", "archival", *TYPE_FIELDS)
TEXT_FIELDS = ("container", "publisher", "place", "volume", "issue", "pages", "doi",
               "url", "isbn", "archive", "short_title", "degree", "accessed",
               "edition", "language", "no_identifier")
NAME_LISTS = ("authors", "editors", "translator")
FIELDS = {"key", "type", "title", "year", *NAME_LISTS, "file", "sha256",
          "access", "first_printed_page", *TEXT_FIELDS}
KEY = re.compile(r"[a-z0-9]+(-[a-z0-9]+){2,}")
EXTENSIONS = {".pdf": "pdf", ".txt": "txt", ".md": "md", ".html": "html", ".htm": "html"}
MIN_READABLE = {"pdf": 20}  # words; a scanned PDF can hold a stray stamp or header
MIN_READABLE_TEXT = 3        # a letter or telegram can be very short
GATE_WORDS = 1000            # the citation gate takes less than this for a landing page
# TeX fonts without a Unicode map give their ligatures as these control characters.
TEX_LIGATURES = str.maketrans({"\x1b": "ff", "\x1c": "fi", "\x1d": "fl", "\x1e": "ffi",
                               "\x1f": "ffl"})


class Refused(Exception):
    pass


# ── extraction ──────────────────────────────────────────────────────────────

class _Text(HTMLParser):
    SKIP = {"script", "style", "noscript", "template", "svg"}
    BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "td", "th",
             "blockquote", "section", "article", "header", "footer", "ul", "ol", "table",
             "title", "nav", "aside", "figcaption", "dt", "dd", "pre", "hr"}
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
            "source", "track", "wbr"}
    HIDING = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.I)

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.open, self.inside = [], [], []      # open: (tag, hidden)
        self.title, self.h1, self.password = "", "", False

    def _hidden(self) -> bool:
        return any(hidden for _, hidden in self.open)

    def _close(self, tag, within=()):
        """Close the nearest open `tag`, not looking past a `within` element."""
        for i in range(len(self.open) - 1, -1, -1):
            if self.open[i][0] == tag:
                del self.open[i:]
                return
            if self.open[i][0] in within:
                return

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        # HTML closes these itself; otherwise a hidden one would swallow its neighbours.
        if tag in self.BLOCK and tag not in ("br", "title"):
            self._close("p", within=("div", "td", "li", "blockquote"))
        if tag == "li":
            self._close("li", within=("ul", "ol"))
        if tag in ("td", "th", "tr"):
            for cell in ("td", "th"):
                self._close(cell, within=("tr", "table"))
        hidden = (tag in self.SKIP or "hidden" in a or a.get("aria-hidden", "").lower() == "true"
                  or bool(self.HIDING.search(a.get("style", ""))))
        if tag not in self.VOID:
            self.open.append((tag, hidden))
        elif hidden:
            return
        if self._hidden():
            return
        if tag == "input" and a.get("type", "").lower() == "password":
            self.password = True
        if tag in self.BLOCK:
            self.out.append("\n")
        if tag in ("title", "h1"):
            self.inside.append(tag)

    def handle_endtag(self, tag):
        self._close(tag)
        if tag in self.BLOCK:
            self.out.append("\n")
        if tag in self.inside:
            self.inside.remove(tag)

    def handle_data(self, data):
        if self._hidden():
            return
        if "title" in self.inside:
            self.title += data
            return
        if "h1" in self.inside:
            self.h1 += data
        self.out.append(re.sub(r"\s+", " ", data))


def _decode(data: bytes) -> str:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", "replace")
    if b"\x00" in data:
        raise Refused("this is a binary file, not text")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace")


ERROR_TITLE = re.compile(
    r"^\W*(40[134]|50[0234])\b|page (was )?not found|^\W*not found|access (is )?denied|"
    r"forbidden\W*$|^\W*(sign|log)[ -]?in\b|just a moment|attention required|"
    r"are you (a )?(robot|human)|captcha|service unavailable|internal server error|bad gateway",
    re.I)
PAYWALL = re.compile(
    r"subscribe (now )?to (continue|read|keep reading|access)|to continue reading|"
    r"(sign|log) in to (continue|read|view|access)|purchase (instant )?access|"
    r"buy (this )?article|enable javascript and cookies|verify(ing)? (that )?you are (a )?human|"
    r"you do not (currently )?have access", re.I)


def _bad_page(parser: _Text, text: str) -> str | None:
    words = quotes.length(quotes.tokens(text))
    if words < 600:
        for head in (parser.title, parser.h1):
            if ERROR_TITLE.search(" ".join(head.split())):
                return f"an error or login page ({' '.join(head.split())!r})"
        if parser.password:
            return "a login page (it asks for a password)"
    if words < 1500:
        m = PAYWALL.search(text)
        if m:
            return f"a paywall or block page ({m.group(0)!r})"
    return None


def extract_text(path: Path, kind: str) -> list[str]:
    """One string per physical page (unpaged formats: one string)."""
    if kind == "pdf":
        try:
            out = subprocess.run(["pdftotext", "-q", "-enc", "UTF-8", str(path.resolve()), "-"],
                                 capture_output=True, timeout=300)
        except FileNotFoundError:
            raise OSError("pdftotext is not installed")
        if out.returncode:
            raise Refused("pdftotext cannot read this PDF (damaged or encrypted)")
        pages = out.stdout.decode("utf-8", "replace").translate(TEX_LIGATURES).split("\f")
        if len(pages) > 1 and not pages[-1].strip():
            pages.pop()
        return pages
    text = _decode(path.read_bytes())
    if kind == "html" or re.match(r"\s*<(!doctype html|html)", text, re.I):
        parser = _Text()
        parser.feed(text)
        parser.close()
        text = re.sub(r"[ \t]*\n\s*", "\n", "".join(parser.out)).strip()
        why = _bad_page(parser, text)
        if why:
            raise Refused(f"this looks like {why}, not the source")
    return [text]


# ── printed page numbers ────────────────────────────────────────────────────

def _edge_numbers(page: str) -> tuple[set[int], set[int]]:
    """(numbers alone on an edge line, all numbers at the ends of edge lines)."""
    lines = page.split("\n")
    alone, every = set(), set()
    for i in quotes.edges(lines):
        line = lines[i].strip()
        m = quotes.PAGE_NUMBER.match(line)
        if m and m.group(1).isdigit():
            alone.add(int(m.group(1)))
            every.add(int(m.group(1)))
        elif len(line) <= 90:
            for m in (re.match(r"(\d{1,4})\s", line), re.search(r"\s(\d{1,4})$", line)):
                if m:
                    every.add(int(m.group(1)))
    return alone, every


def printed_offset(texts: list[str]) -> int | None:
    """printed = physical + offset, or None when it cannot be read with confidence."""
    votes = Counter()
    for n, page in enumerate(texts, 1):
        for number in _edge_numbers(page)[1]:
            votes[number - n] += 1
    top = votes.most_common(2)
    if not top:
        return None
    offset, count = top[0]
    second = top[1][1] if len(top) > 1 else 0
    if count < max(3, len(texts) * 0.4) or count < 2 * second or len(texts) + offset < 1:
        return None
    return offset


def build_pages(texts: list[str], kind: str, first_printed: int | None) -> list[dict]:
    if kind != "pdf":
        if first_printed is not None:
            raise Refused("first_printed_page only applies to a PDF: this file has no pages")
        return [{"n": 1, "printed": None, "text": texts[0]}]
    offset = printed_offset(texts)
    if first_printed is not None:
        if offset is not None and offset != first_printed - 1:
            raise Refused(f"first_printed_page is {first_printed}, but the page numbers in the "
                          f"file say PDF page 1 is {offset + 1}")
        offset = first_printed - 1
    pages = []
    for n, text in enumerate(texts, 1):
        printed = None
        if offset is not None:
            alone, every = _edge_numbers(text)
            contradicted = first_printed is None and alone and n + offset not in every
            if n + offset >= 1 and not contradicted:
                printed = str(n + offset)
            else:
                lines = text.split("\n")
                for i in quotes.edges(lines):
                    if re.fullmatch(r"[ivxl]{1,7}", lines[i].strip()):
                        printed = lines[i].strip()
        pages.append({"n": n, "printed": printed, "text": text})
    return pages


def load_pages(path: Path, record: dict) -> list[dict]:
    """Extract afresh from the original file. Raises Refused."""
    kind = EXTENSIONS.get(path.suffix.lower())
    if not kind:
        raise Refused(f"unsupported file type {path.suffix!r} (pdf, txt, md, html)")
    pages = build_pages(extract_text(path, kind), kind, record.get("first_printed_page"))
    readable = "\n".join("\n".join(lines) for lines in quotes.strip_furniture(pages))
    words = [w for w in quotes.tokens(readable)     # no stray digits or single letters
             if quotes.length([w]) < 1 or len(w) > 1 and w.isalpha()]
    if quotes.length(words) < MIN_READABLE.get(kind, MIN_READABLE_TEXT):
        raise Refused("no readable text (a scan without a text layer, or an empty file): "
                      "run OCR or find a text copy")
    return pages


# ── what the citation gate will refuse ────────────────────────────────────────

def _squash(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if unicodedata.category(c) not in ("Cf", "Mn"))
    return " ".join(re.findall(r"[^\W_]+", text.casefold()))


def gate_warnings(record: dict, pages: list[dict], paged: bool) -> list[str]:
    """Flag likely citation and formatting problems before the writing."""
    out = []
    if record.get("type") == "speech" and not record.get("event") and (
            record.get("event_place") or record.get("place")):
        out.append("APA and Chicago can omit a talk's location without the event name. "
                   "Give event if known.")
    if not record.get("authors") and (record.get("url") or record.get("doi")):
        out.append("it has a link and no author: the citation gate passes it only if the link opens, the title matches and neither page nor DOI names an author the record leaves out")
    everything = " ".join(p["text"] for p in pages)
    if paged:
        opening = _squash(" ".join(p["text"] for p in pages[:3]))
    else:
        words = _squash(everything).split()
        opening = " ".join(words[:max(1500, len(words) // 20)])
    title = _squash(record["title"])
    letters = title.replace(" ", "")
    if title not in opening and not (len(letters) >= 25 and letters in opening.replace(" ", "")):
        out.append("the title is not printed in the file's opening pages, so the citation gate "
                   "will stop it: give the title as printed, or expect to need another copy")
    count = len(everything.split())
    if count < GATE_WORDS:
        out.append(f"the text has {count} words and the citation gate needs 1,000 words "
                   "(counted between spaces): it cannot pass as it is")
    return out


# ── records ─────────────────────────────────────────────────────────────────

ARXIV = re.compile(
    r"(?:(?:https?://)?(?:[\w-]+\.)?arxiv\.org/(?:abs|pdf|html|src|format|e-print)/"
    r"|(?:https?://(?:dx\.)?doi\.org/|doi:\s*)?10\.48550/arxiv\.)"
    r"([0-9]{4}\.[0-9]{4,5}|[a-z-]+(?:\.[a-z]{2})?/[0-9]{7})(v.*)?", re.I)


def preprint_revision(record):
    """Return the independent version and any exact arXiv identifier. Never guess a revision."""
    version = record.get("version")
    if version is not None:
        match = re.fullmatch(r"[vV]?([1-9][0-9]*)", str(version))
        if not match:
            raise Refused("version must be a positive whole number such as 2 or v2")
        version = match[1]
    work, identifier = None, None
    for field in ("url", "doi"):
        link = str(record.get(field) or "").strip()
        path = re.split(r"[?#]", link)[0].rstrip("/").removesuffix(".pdf")
        arxiv = ARXIV.fullmatch(path)
        if arxiv:
            if work and arxiv[1].lower() != work.lower():
                raise Refused("the URL and DOI refer to different arXiv records")
            work = arxiv[1]
            if arxiv[2]:
                identifier = work + arxiv[2]
                if not version or arxiv[2].lower() != "v" + version:
                    raise Refused(f"version must match the arXiv revision in {field}")
        # Other repositories may expose a numbered revision in the path or query.
        for revision in re.findall(r"(?:[/.-]|(?<=\d))v([0-9]+)(?=\.full\b|$)", path, re.I) + re.findall(
                r"[?&]version=v?([0-9]+)(?=[&#]|$)", link, re.I):
            if revision != version:
                raise Refused(f"version must match revision {revision} in {field}")
    return version, identifier


def date_parts(value):
    """Check the calendar date without adding precision to the citation."""
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}(-[0-9]{2}){0,2}", value):
        raise ValueError
    date.fromisoformat((value + "-01-01")[:10])
    return [int(p) for p in value.split("-")]


def record_problems(r) -> list[str]:
    """`file` and `sha256` are add-source's to fill in; anything given is replaced."""
    if not isinstance(r, dict):
        return ["the record must be a JSON object"]
    kind = r.get("type")
    extra = TYPE_FIELDS.get(kind, ()) if isinstance(kind, str) else ()
    out = [f"unknown field {k!r}" for k in sorted(set(r) - FIELDS - set(extra))]
    key = r.get("key")
    if not isinstance(key, str) or not KEY.fullmatch(key):
        out.append("key must be lowercase family-year-title words joined by hyphens")
    year = r.get("year")
    if year is not None and type(year) is not int:
        out.append("year must be a whole number or null")
    elif isinstance(key, str) and year is not None and f"-{year}-" not in key:
        out.append(f"key must contain the year, as family-{year}-title")
    if kind not in TYPES:
        out.append("type must be one of " + ", ".join(TYPES))
    if kind == "conference" and not str(r.get("container") or "").strip():
        out.append("a conference paper needs the proceedings title in container")
    if kind in ("preprint", "speech") and r.get("container"):
        out.append(f"a {kind} cannot have a container")
    if kind == "preprint":
        try:
            preprint_revision(r)
        except Refused as e:
            out.append(str(e))
    for field in extra:
        value = r.get(field)
        if value is None or field == "version":
            continue
        if field in ("issued", "event_date"):
            try:
                if date_parts(value)[0] != year and field == "issued":
                    out.append("issued must agree with year")
            except ValueError:
                out.append(f"{field} must be a date in YYYY, YYYY-MM or YYYY-MM-DD form")
        elif not isinstance(value, str) or not value.strip():
            out.append(f"{field} must be non-empty text or null")
    for name in ("title", "access"):
        if not isinstance(r.get(name), str) or not r[name].strip():
            out.append(f"{name} is required")
    for name in NAME_LISTS:
        people = r.get(name, [])
        if not isinstance(people, list) or not all(
                isinstance(p, dict) and isinstance(p.get("family"), str) and p["family"].strip()
                for p in people):
            out.append(f"{name} must be a list of {{family, given}}")
    for name in TEXT_FIELDS:
        if r.get(name) is not None and not isinstance(r[name], str):
            out.append(f"{name} must be text or null")
    if not any(isinstance(r.get(n), str) and r[n].strip() for n in ("doi", "url", "isbn", "archive")):
        reason = r.get("no_identifier")
        if not (isinstance(reason, str) and len(reason.split()) >= 3):
            out.append("needs at least one of doi, url, isbn or archive, or no_identifier saying "
                       "in words why there is none")
    first = r.get("first_printed_page")
    if first is not None and (type(first) is not int or first < 1):
        out.append("first_printed_page must be a positive whole number")
    return out


def read_sources(project: Path) -> list[dict]:
    path = project / "sources.json"
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
        raise ValueError("sources.json must be a list of source records")
    return data


def _write_json(path: Path, data) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


@contextlib.contextmanager
def _locked(project: Path):
    """One writer of sources.json at a time, across processes."""
    with open(project / ".sources.lock", "a+b") as f:
        try:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)                  # released on close
            yield
        except ImportError:                                # Windows
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def add_source(project: Path, record: dict, file: Path, refresh: bool = False,
               replace: bool = False) -> dict:
    """`refresh` re-reads an existing key from the very same file; `replace` gives
    an existing key a new file, record or both."""
    problems = record_problems(record)
    if problems:
        raise Refused("; ".join(problems))
    if not file.is_file():
        raise OSError(f"no such file: {file}")
    kind = EXTENSIONS.get(file.suffix.lower())
    if not kind:
        raise Refused(f"unsupported file type {file.suffix!r} (pdf, txt, md, html)")
    key = record["key"]
    pages = load_pages(file, record)                       # slow, so outside the lock
    with _locked(project):
        known = read_sources(project)
        folder = project / "sources" / key
        old = next((r for r in known if r.get("key") == key), None)
        digest = sha256(file)
        if replace:
            if old is None:
                raise Refused(f"nothing to replace: {key} is not a source yet")
        elif refresh:
            if old is None:
                raise Refused(f"nothing to refresh: {key} is not a source yet")
            if digest != old.get("sha256") or old.get("file") != f"sources/{key}/original.{kind}":
                raise Refused(f"--refresh takes the same file {key} was added from")
        elif old is not None:
            raise Refused(f"duplicate key: {key} is already a source (to swap in a new file or "
                          "record use --replace; --refresh re-reads the same file)")
        for r in known:
            if r is not old and r.get("sha256") == digest:
                raise Refused(f"duplicate file: already added as {r.get('key')}")
        folder.mkdir(parents=True, exist_ok=True)          # may be left by a crashed add
        stored = folder / f"original.{kind}"
        if not (stored.exists() and stored.samefile(file)):
            shutil.copyfile(file, stored)
        for other in folder.glob("original.*"):            # a replaced file of another type
            if other != stored:
                other.unlink()
        record = {**{f: None for f in TEXT_FIELDS}, **{f: [] for f in NAME_LISTS}, "year": None,
                  **record, "file": f"sources/{key}/original.{kind}", "sha256": digest}
        _write_json(folder / "pages.json", pages)
        others = [record if r is old else r for r in known]
        _write_json(project / "sources.json", others if old is not None else known + [record])
    return {"record": record, "pages": pages, "paged": kind == "pdf"}


# ── command line ────────────────────────────────────────────────────────────

def add_parser(sub):
    p = sub.add_parser("add-source", help="add a source file and extract its text")
    p.add_argument("--record", required=True, help="JSON file with the source record")
    p.add_argument("--file", required=True)
    again = p.add_mutually_exclusive_group()
    again.add_argument("--refresh", action="store_true",
                       help="re-extract a source already added, from the same file")
    again.add_argument("--replace", action="store_true",
                       help="give a source already added a new file and/or record")
    p.set_defaults(func=run, source_command="add-source")
    q = sub.add_parser("pages", help="print a source's text")
    q.add_argument("key")
    q.add_argument("--page", help="printed page number")
    q.set_defaults(func=run, source_command="pages")
    for parser in (p, q):
        parser.add_argument("--project", default=".")
        parser.add_argument("--json", action="store_true")


def run(args) -> int:
    project = Path(args.project)
    try:
        if not (project / "paper.json").is_file():
            raise OSError(f"{project} has no paper.json")
        if args.source_command == "add-source":
            record = json.loads(Path(args.record).read_text(encoding="utf-8"))
            added = add_source(project, record, Path(args.file), args.refresh, args.replace)
            return _report_added(added, args.json)
        return _print_pages(project, args.key, args.page, args.json)
    except Refused as e:
        if args.json:
            print(json.dumps({"passed": False, "refused": str(e)}))
        else:
            print(f"refused: {e}")
        return 1
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        if args.json:
            print(json.dumps({"passed": False, "error": str(e)}))
        print(f"cannot run: {e}", file=sys.stderr)
        return 2


def _report_added(added: dict, as_json: bool) -> int:
    pages, key = added["pages"], added["record"]["key"]
    numbered = [p["printed"] for p in pages if p["printed"]]
    blank = [p["n"] for p in pages if len(p["text"].strip()) < 20]
    warnings = gate_warnings(added["record"], pages, added["paged"])
    if as_json:
        print(json.dumps({"passed": True, "key": key, "pages": len(pages),
                          "printed": numbered, "pages_without_text": blank, "warnings": warnings}))
        return 0
    print(f"read {key}: {len(pages)} page(s)")
    if numbered:
        print(f"printed pages {numbered[0]} to {numbered[-1]}")
    elif added["paged"]:
        print("printed page numbers unknown (set first_printed_page in the record if you know it)")
    else:
        print("unpaged text")
    if blank:
        print("warning: no text on PDF page(s) " + ", ".join(map(str, blank)))
    for warning in warnings:
        print("warning: " + warning)
    return 0


def _print_pages(project: Path, key: str, page: str | None, as_json: bool) -> int:
    record = next((r for r in read_sources(project) if r.get("key") == key), None)
    if record is None or not KEY.fullmatch(key):
        raise ValueError(f"no source {key!r}")
    pages = json.loads((project / "sources" / key / "pages.json").read_text(encoding="utf-8"))
    paged = str(record.get("file")).endswith(".pdf")
    if page is not None:
        pages = [p for p in pages if p["printed"] == page]
        if not pages:
            raise ValueError(f"cannot resolve printed page {page} of {key}: "
                             + ("no page is known to carry that number" if paged
                                else "this source is unpaged text"))
    if as_json:
        print(json.dumps(pages, ensure_ascii=False))
        return 0
    for p in pages:
        if p["printed"]:
            label = f"p. {p['printed']}"
        elif paged:
            label = f"PDF page {p['n']} (printed page unknown)"
        else:
            label = "unpaged text"
        print(f"--- {label} ---\n{p['text'].strip()}\n")
    return 0
