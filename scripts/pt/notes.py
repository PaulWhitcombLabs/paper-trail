"""check-notes: every note is well formed and its quote stands where it says."""

import hashlib
import json
import re
import sys
from pathlib import Path

from . import quotes, sources

BEARS_ON = ("supports", "complicates", "contradicts", "background")
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
MAX_LOCATOR = 80
UNCHECKED = "locator not checked by code"
REPORT_LINE = re.compile(r"report line ([1-9][0-9]*)")


def note_problems(n: dict) -> list[str]:
    out = []
    if not isinstance(n.get("id"), str) or not ID.fullmatch(n["id"]):
        out.append("id must be letters, digits, dots, hyphens")
    for name in ("source", "quote", "paraphrase"):
        if not isinstance(n.get(name), str) or not n[name].strip():
            out.append(f"{name} is required")
    if n.get("bears_on") not in BEARS_ON:
        out.append("bears_on must be one of " + ", ".join(BEARS_ON))
    page = n.get("page")
    if "page" not in n or not (page is None or isinstance(page, str) and page.strip()):
        out.append("page must be the printed page as text, or null")
    locator = n.get("locator")
    if locator is not None:
        if not (isinstance(locator, str) and locator.strip() and len(locator) <= MAX_LOCATOR):
            out.append(f"locator must be a short text, at most {MAX_LOCATOR} characters")
        elif page is not None:
            out.append("locator is only for a note whose page is null")
    return out


def _open_source(project: Path, record: dict):
    """(Source, "", "") or (None, finding kind, why its text cannot be trusted)."""
    key = record["key"]
    original = project / str(record.get("file"))
    stored = project / "sources" / key / "pages.json"
    if original.parent.resolve() != stored.parent.resolve() or not original.is_file():
        return None, "no-text", "the source file is missing"
    if sources.sha256(original) != record.get("sha256"):
        return None, "no-text", "the source file has changed since it was added"
    if not stored.is_file():
        return None, "no-text", "pages.json is missing"
    try:
        pages = sources.load_pages(original, record)
    except sources.Refused as e:
        return None, "no-text", str(e)
    try:
        same = json.loads(stored.read_text(encoding="utf-8")) == pages
    except ValueError:
        same = False
    if not same:
        return None, "stale-pages", (
            "pages.json differs from a fresh extraction of the unchanged source file (likely a "
            "different pdftotext version, or pages.json was edited): run add-source again with "
            "--refresh")
    # Only interpret Markdown structure in an unmodified, literal report.
    markdown = (record.get("type") == "report" and original.suffix.lower() == ".md"
                and len(pages) == 1
                and hashlib.sha256(pages[0]["text"].encode("utf-8")).hexdigest() == record["sha256"])
    return quotes.Source(pages, markdown=markdown), "", ""


def _report_line(record, source, locator, quote):
    """Check a literal line only after the source and normal quote checks pass."""
    match = REPORT_LINE.fullmatch(locator)
    if not match or record.get("type") != "report" or Path(record["file"]).suffix not in {".md", ".txt"}:
        return "unchecked", UNCHECKED
    text = source.pages[0]["text"]
    # Decoding legacy encodings or extracting disguised HTML can change the lines.
    if hashlib.sha256(text.encode("utf-8")).hexdigest() != record["sha256"]:
        return "unchecked", UNCHECKED
    start = text.find(quote)
    if start < 0 or "\n" in quote or "\r" in quote:
        return "unchecked", f"{UNCHECKED} (no exact single-line quote)"
    if text.find(quote, start + 1) >= 0:
        return "unchecked", f"{UNCHECKED} (quote occurs more than once)"
    # Like the writer, count empty lines and treat CRLF as one break.
    lines = re.split(r"\r\n|\r|\n", text)
    number = int(match[1])
    if number > len(lines) or quote not in lines[number - 1]:
        return "wrong-line", f"the exact quote is not on {locator}"
    if lines[number - 1] != quote:
        return "unchecked", f"{UNCHECKED} (quote covers only part of the line)"
    return "verified", "unique exact match for the whole line (claim not checked)"


def check_notes(project: Path, *, verified=None) -> tuple[list[dict], list[dict], int]:
    """Return findings, notices and count. Optionally collect verified locators."""
    records, ambiguous = {}, set()
    for record in sources.read_sources(project):
        key = record.get("key")
        if isinstance(key, str) and sources.KEY.fullmatch(key):
            if key in records:
                ambiguous.add(key)
            records[key] = record
    findings, notices, seen, opened, total = [], [], set(), {}, 0
    for path in sorted((project / "notes").glob("*.json")):
        notes = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(notes, list) or not all(isinstance(n, dict) for n in notes):
            raise ValueError(f"notes/{path.name} must be a list of notes")
        for i, note in enumerate(notes):
            total += 1
            name = str(note.get("id") or f"{path.name}[{i}]")
            key = note.get("source") if isinstance(note.get("source"), str) else ""

            def add(kind, detail, diffs=()):
                findings.append({"kind": kind, "note": name, "source": key,
                                 "detail": detail, "diffs": list(diffs)})

            bad = note_problems(note)
            if bad:
                add("invalid", "; ".join(bad))
            duplicate = name in seen
            if duplicate:
                add("duplicate-id", "this id is used more than once")
            seen.add(name)
            if key and key != path.stem:
                add("invalid", f"a note on {key} belongs in notes/{key}.json")
            if bad:
                continue
            locator = note.get("locator")
            status, detail = "unchecked", UNCHECKED
            if key not in opened:
                opened[key] = (_open_source(project, records[key]) if key in records else
                               (None, "invalid", "source is not in sources.json"))
            source, kind, why = opened[key]
            if source is None:
                add(kind, why)
            else:
                result = source.check(note["quote"], note["page"])
                if result["kind"] != "ok":
                    add(result["kind"], result["detail"], result["diffs"])
                elif locator and key == path.stem and key not in ambiguous and not duplicate:
                    status, detail = _report_line(records[key], source, locator, note["quote"])
            if locator:
                item = {"note": name, "source": key, "locator": locator, "detail": detail}
                if status == "wrong-line":
                    add(status, detail)
                elif status == "verified":
                    if verified is not None:
                        verified.append(item)
                else:
                    notices.append(item)
    if not total:
        findings.append({"kind": "no-notes", "note": "", "source": "",
                         "detail": "there are no notes to check", "diffs": []})
    return findings, notices, total


def add_parser(sub):
    p = sub.add_parser("check-notes", help="check every note's quote against its source")
    p.add_argument("--project", default=".")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=run)


def run(args) -> int:
    project = Path(args.project)
    try:
        if not (project / "paper.json").is_file():
            raise OSError(f"{project} has no paper.json")
        verified = []
        findings, notices, total = check_notes(project, verified=verified)
    except (OSError, ValueError) as e:
        if args.json:
            print(json.dumps({"check": "notes", "passed": False, "error": str(e)}))
        print(f"cannot run: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({"check": "notes", "passed": not findings, "notes": total,
                          "findings": findings, "notices": notices,
                          "verified_locators": verified}, ensure_ascii=False))
    else:
        for f in findings:
            where = f"{f['note']}: " if f["note"] else ""
            print(f"[{f['kind']}] {where}{f['detail']}")
            for d in f["diffs"][:5]:
                print(f"    quote: {d['quote'] or '(nothing)'}   source: {d['source'] or '(nothing)'}")
        for n in notices:
            print(f"[note] {n['note']}: locator {n['locator']!r}: {n['detail']}")
        for n in verified:
            print(f"[verified] {n['note']}: locator {n['locator']!r}: {n['detail']}")
        print(f"check-notes: {total} note(s), {len(findings)} finding(s)")
    return 1 if findings else 0
