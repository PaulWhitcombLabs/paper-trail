"""The gate a paper must pass before its citations are trusted.

Every command fails closed: anything unread, unchecked or unreachable is "not
checked" and never a pass. No model is called from here; the calling agent runs
the two reviewers and hands their answers back.

    python3 run.py paper check --paper paper.md --work ./work [--fetch]
"""
from __future__ import annotations

import argparse
import contextlib
import datetime
import difflib
import hashlib
import http.client
import importlib
import io
import ipaddress
import json
import os
import random
import re
import secrets
import socket
import sys
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path

from . import paper_held
from . import paper_inventory as pi
from .paper_held import clean, squash

__all__ = ["main"]

FIXED_LINE = ("This checks that sources exist and that the words match. Whether a paraphrase or a quotation is "
              "used fairly is a judgment, made here by two AI reviewers.")
FAIR = "exact words (checked by the tool), fair use (two AI reviewers)"
OPENING_SHOWN, END_SHOWN = 4000, 1000    # characters of each file the reviewers see: title page and end
LEAST_WORDS = 1000                 # only rules out landing and abstract pages
SAME_BOOK = "found; two AI reviewers say the journal, book or conference it names is the one on the record"
FILE_PROOF = "confirmed from the file on record and both reviewers, not by a catalog"
LINK_PROOF = "confirmed by its link and both reviewers; no author was checked, because the entry names none"
PACKET_SIZE = 20
MAX_DOWNLOAD = 60 * 1024 * 1024
MIN_PASSAGE_WORDS = 4
MIN_EVIDENCE_WORDS = 4
NOT_A_SOURCE_NAMED = "names a source without a citation the tool can check"
WRONG_WORK = "this file doesn't look like the cited work"
ONE_REVIEWER = "the two reviews came from one reviewer; get a second, separate one"
SOURCE_RULE = 2                  # raised when what a download must be to count changes
NO_NEW = "listed_source_no_new_claim"
SUPPORTED_BY = "supported_by"
LINK_FIELDS = ("citation_id", "reference_id", "claim_key")
ANSWERS = {"quotation": ("fair", "misleading"), "work": ("yes", "no", "silent"),     # others: supported or not
           "book": ("yes", "no")}
STORED = ("supported", "not_supported", "silent")      # how the answers are recorded, in the same order
SHAPE = ('[{{"citation_id": "{c}", "reference_id": "{r}", '
         '"passages": ["exact words copied from that source"]}}]')
WAITING = {"not_read", "held", "not_reviewed", "evidence_not_in_text", "step_not_run"}
PAGE_NOTE = "Page numbers are not checked. Nothing here shows that words are on the page a citation gives."
NOT_CHECKED = {"no_passage", "not_reviewed", "no_source_text", "reference_not_checked",
               "evidence_not_in_text", "step_not_run", "stale", "not_read", "held"}
# Words that only hand over to a quotation and claim nothing of their own.


_RUN = ""                       # one value for each command line run


class BadInput(Exception):
    pass


# ---- the work folder --------------------------------------------------------

def _read_json(path: Path, default=None):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BadInput(f"{path.name} is not readable JSON: {exc}") from None


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temp.replace(path)


def _module(name):
    try:
        return importlib.import_module(f"concordance.{name}")
    except ModuleNotFoundError as exc:
        raise BadInput(f"the {name} module is missing from this copy of the skill: {exc}") from None


def _inventory(work: Path) -> dict:
    """The inventory, rebuilt from the paper so that nobody can thin it by hand."""
    saved = _read_json(work / "inventory.json")
    if not saved:
        raise BadInput("no inventory in the work folder; run: paper inventory --paper FILE --work DIR")
    try:
        return _with_mentions(pi.build(saved["paper"]), _passage_rows(work))
    except pi.InputError as exc:
        raise BadInput(str(exc)) from None


def _current(work: Path) -> dict:
    """The inventory for a step: the paper must not have changed since it was listed."""
    inv = _inventory(work)
    if inv["paper_sha256"] != _read_json(work / "inventory.json")["paper_sha256"]:
        raise BadInput("the paper changed since the inventory; run paper inventory again")
    return inv


def _with_mentions(inv: dict, rows: dict) -> dict:
    """A listed author named again without a citation is judged like a citation once passages are given for it."""
    cited = {r["id"] for r in inv["references"] if r["cited"]}
    for m in inv["mentions"]:
        ids = [rid for rid in m["reference_ids"] if (m["id"], rid) in rows and rid in cited]
        if ids:
            inv["citations"].append({**m, "reference_ids": ids, "missing": [], "quote_ids": [], "block": False,
                                     "style": "mention"})
    checked = {c["id"] for c in inv["citations"]}
    inv["named_without_citation"] = [n for n in inv["named_without_citation"] if not set(n["ids"]) <= checked]
    return inv


def _manifest(work: Path) -> dict:
    return _read_json(work / "sources.json", {"sources": {}})["sources"]


def _lookups(work: Path) -> dict:
    return (_read_json(work / "steps" / "references.json", {}) or {}).get("results", {})


def _unmarked(text: str) -> str:
    """Affiliation numbers that a title page glues to a name ("Hu1") taken off."""
    return re.sub(r"(?<=[^\W\d_]{2})\d{1,2}\b", "", text)


def _before_references(source) -> list:
    """(block, its text) up to the file's own reference heading, where other works' titles begin."""
    blocks = source.blocks
    if source.path and source.path.suffix.lower() == ".txt":   # a heading line can be glued into a paragraph
        lines = source.path.read_bytes().decode("utf-8-sig", "replace").splitlines()
        stop = next((n for n, line in enumerate(lines) if pi._REF_HEADING.match(line.strip("*_ "))), None)
        if stop is not None:
            blocks = _module("source_text")._text_blocks("\n".join(lines[:stop]))
    out = []
    for block in blocks:
        if any(pi._REF_HEADING.match(h.strip("*_ ")) for h in block.heading_path or ()):
            break
        lines = block.text.split("\n")
        stop = next((n for n, line in enumerate(lines) if pi._REF_HEADING.match(line.strip("*_ "))), None)
        out.append((block, block.text if stop is None else "\n".join(lines[:stop])))
        if stop is not None:
            break
    return out


def _opening(source) -> str:
    """Where a work names itself: pages 1 to 3 of a PDF, else the first 5% or 1,500 words, whichever is more.

    It never runs into the file's own reference list.
    """
    own = _before_references(source)
    if any(block.page is not None for block in source.blocks):
        return _unmarked(squash(" ".join(t for b, t in own if b.page is None or b.page <= 3)))
    words = _unmarked(squash(" ".join(t for _, t in own))).split()
    return " ".join(words[:max(1500, len(words) // 20)])


def _as_named(ref: dict, result: dict) -> dict:
    """The entry, taking title and authors from its confirmed record when no title could be read."""
    record = result.get("record") or {}
    if ref["title"] or result.get("status") != "found" or not record.get("title"):
        return ref
    return {**ref, "title": record["title"], "authors": list(record.get("authors") or ref["authors"])}


def _too_short(words: int) -> str:
    return "" if words >= LEAST_WORDS else f"it has only {words} words (at least {LEAST_WORDS:,} expected)"


def _named_in(start: str, author: str) -> bool:
    name = squash(pi._surname(author))
    return bool(name) and (f" {name} " in start or not name.isascii() and name in start)


def _not_the_work(source, ref: dict, result: dict, *, reports=None, ending="") -> str:
    """Why this text cannot be the cited work; "" when nothing says it is not."""
    ref = _as_named(ref, result)
    start = f" {_opening(source)} "
    title = squash(ref["title"])
    if not title:
        return "the entry has no title to look for in it"
    # Small capitals come out of a PDF as split words, so a long title may also match without spaces.
    letters = title.replace(" ", "")
    if f" {title} " not in start and not (len(letters) >= 25 and letters in start.replace(" ", "")):
        return "the title is not in its opening pages (a bibliography further on does not count)"
    if ref["authors"] and not result.get("no_author") and not any(_named_in(start, a) for a in ref["authors"]):
        return "no cited author's name is in its opening pages"
    short = _too_short(len(" ".join(block.text for block in source.blocks).split()))
    # Only the importing application supplies these records, never a CLI option,
    # URL, source manifest, reviewer verdict or access label.
    if reports and ref["id"] in reports:
        report = reports[ref["id"]]
        if not (_module("reviewed").valid(report) and source.sha256 == report["sha256"]
                and ending == "." + report["format"] and ref["title"] == report["title"]
                and ref["year"] == str(report["year"]) and not any(ref[k] for k in ("doi", "url", "arxiv"))
                and ref["authors"] == [a["family"] + (", " + a["given"] if a["given"] else "")
                                       for a in report["authors"]]):
            return "the reviewed internal report does not match this file and reference"
        return ""
    return short


def _whole_text(source) -> str:
    """Everything the tool read from a source file, in order, for a reviewer to read or search."""
    out, page = [], None
    if source.unread:
        out.append(f"[Not in this text: {source.unread}]")
    for block in source.blocks:
        if block.page is not None and block.page != page:
            page = block.page
            out.append(f"[page {page}]")
        out.append(block.markup or (f"- {block.text}" if block.item else block.text))
    return "\n\n".join(out) + "\n"


def _key(kind: str, shown: list, passages: list, shas: list) -> str:
    """One approval covers exactly this: what was shown, the passage words and the source files."""
    st = _module("source_text")
    words = sorted({st.fold(p["passage"]).strip(" .,;:!?\"'") for p in passages})
    return hashlib.sha256(json.dumps([kind, shown, words, sorted(shas)]).encode()).hexdigest()


def _work_items(inv: dict, loaded: dict, results: dict) -> list:
    """Both reviewers' questions about an entry itself.

    Is the file the work it names? And, where only the wording of a book's or meeting's name
    differs from the record, are the two names the same one?
    """
    items = []
    for ref in inv["references"]:
        if not ref["cited"]:
            continue
        about = {"claim": ref["raw"], "reference_ids": [ref["id"]], "citation_ids": _citing(inv, ref["id"]),
                 "line": ref["line"]}
        result = results.get(ref["id"]) or {}
        names = result.get("book_name")
        if names and result["status"] == "not_checked":
            items.append({"key": _key("book", [ref["raw"], names], [], []), "kind": "book", "names": names,
                          "passages": [], **about})
        if ref["id"] in loaded:
            source = loaded[ref["id"]]
            text = "\n".join(block.text for block in source.blocks)
            passages = [{"for": f"{end} {len(part):,} characters", "passage": part, "context": part, "source": 1}
                        for end, part in (("opening", text[:OPENING_SHOWN]), ("closing", text[-END_SHOWN:]))]
            # "sources" gives the reviewer the whole file, to look for an author the entry leaves out
            unnamed = {"no_named_author": True, "sources": [ref["id"]]} if result.get("no_author") else {}
            items.append({"key": _key("work", [ref["raw"], *(["no named author"] if unnamed else [])], passages, [source.sha256]), "kind": "work",
                          "words": len(text.split()), "passages": passages, **unnamed, **about})
    return items


def _file_may_prove(inv: dict, results: dict, loaded: dict) -> set:
    """Entries the lookup left to their own file, whose opening names every author the entry does.

    A name that cannot be read there leaves the entry not checked. An entry that names
    no author has none to find, and is left here only when its own link opened. Both
    reviewers still have to say the file is that work.
    """
    out, et_al = set(), _module("references")._ET_AL
    for ref in inv["references"]:
        result = results.get(ref["id"]) or {}
        if ref["cited"] and ref["id"] in loaded and result.get("status") == "not_checked" \
                and result.get("no_author"):
            out.add(ref["id"])
        elif ref["cited"] and ref["id"] in loaded and result.get("status") == "not_checked" \
                and result.get("needs_file_proof") and ref["authors"]:
            start = f" {_opening(loaded[ref['id']])} "
            names = [a for a in ref["authors"] if not et_al.match(a)]     # "et al.": the first is left
            if names and all(_named_in(start, a) for a in names):
                out.add(ref["id"])
    return out


def _sources(work: Path, inv: dict | None = None, reports=None):
    """(loaded sources by reference id, problems by reference id, unrecorded files)."""
    st = _module("source_text")
    loaded, broken = {}, {}
    manifest = _manifest(work)
    refs = {r["id"]: r for r in (inv or _current(work))["references"]}
    results = _lookups(work)
    recorded = set()
    folder = work / "sources"
    for rid, record in manifest.items():
        path = folder / Path(record["file"]).name
        recorded.add(path.name)
        if not path.is_file():
            broken[rid] = ("source_changed", f"the recorded source file {path.name} is gone")
        elif record["how"] == "downloaded" and record.get("rule") != SOURCE_RULE:
            broken[rid] = ("no_source_text", f"the file from {record['from']} was downloaded under older rules; "
                           "run paper check --fresh --fetch")
        elif pi.sha256_file(path) != record["sha256"]:
            broken[rid] = ("source_changed", f"the source file {path.name} changed since it was recorded")
        else:
            try:
                loaded[rid] = st.load_source(path)
                if loaded[rid].sha256 != record["sha256"]:
                    del loaded[rid]
                    broken[rid] = ("source_changed", f"the source file {path.name} changed since it was recorded")
            except st.SourceError as exc:
                broken[rid] = ("no_source_text", f"the source file {path.name} has no readable text: {exc}")
            local = reports if record["how"] == "supplied by hand" else None
            why = _not_the_work(loaded[rid], refs[rid], results.get(rid) or {}, reports=local, ending=path.suffix) \
                if rid in loaded and rid in refs else ""
            if why:
                del loaded[rid]
                broken[rid] = ("wrong_source", f"{WRONG_WORK}: {why}")
    loose = sorted(p.name for p in folder.glob("*") if p.name not in recorded) if folder.is_dir() else []
    return loaded, broken, loose


def _source_shas(work: Path) -> dict:
    return {rid: record["sha256"] for rid, record in sorted(_manifest(work).items())}


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _count(work: Path, step: str) -> None:
    """How often each step has run, and in which run it last did."""
    runs = _read_json(work / "runs.json", {})
    old = runs.get(step, {})
    runs[step] = {"runs": old.get("runs", 0) + 1, "run": _RUN, "time": _now()}
    _write_json(work / "runs.json", runs)


def _step_summary(work: Path) -> dict:
    return {step: {"runs": r["runs"], "this_run": r["run"] == _RUN, "time": r["time"]}
            for step, r in _read_json(work / "runs.json", {}).items()}


def _save_step(work: Path, name: str, inv: dict, **data) -> None:
    _count(work, name)
    _write_json(work / "steps" / f"{name}.json", {"paper_sha256": inv["paper_sha256"], **data})


def _passages_sha(work: Path) -> str:
    path = work / "passages.json"
    return pi.sha256_file(path) if path.is_file() else ""


def _passage_rows(work: Path) -> dict:
    rows = _read_json(work / "passages.json", [])
    out: dict = {}
    if not isinstance(rows, list):
        raise BadInput("passages.json must be a list")
    for row in rows:
        if not (isinstance(row, dict) and isinstance(row.get("citation_id"), str)
                and isinstance(row.get("reference_id"), str) and isinstance(row.get("passages"), list)
                and all(isinstance(p, str) for p in row["passages"])):
            raise BadInput('each passages.json row needs "citation_id", "reference_id" and "passages"')
        out.setdefault((row["citation_id"], row["reference_id"]), []).extend(row["passages"])
    return out


def _marks(work: Path) -> dict:
    data = _read_json(work / "marks.json", {})
    rows = data.get("not_source_quotation", []) if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise BadInput('marks.json must look like {"not_source_quotation": [{"id": ..., "reason": ...}]}')
    return {r["id"]: r["reason"].strip() for r in rows
            if isinstance(r, dict) and isinstance(r.get("reason"), str) and r["reason"].strip()
            and isinstance(r.get("id"), str)}


# ---- checks ----------------------------------------------------------------

def _label(ref: dict) -> str:
    return f"{ref['id']} ({ref['title'] or ref['raw'][:60]})"


def _problem(kind, line, what, fix, citations=()):
    return {"kind": kind, "line": line, "what": what, "fix": fix, "citation_ids": list(citations)}


def _citing(inv, rid):
    return [c["id"] for c in inv["citations"] if rid in c["reference_ids"]]


def _reference_problems(inv: dict, results: dict, left_to_file: set) -> list[dict]:
    out = []
    kinds = {"found_wrong_details": ("reference_wrong_details", "exists but its details are wrong",
                                     "correct the entry from the real record, or cut it"),
             "not_found": ("reference_not_found", "was not found anywhere",
                           "cut it and every claim resting on it, or give a DOI or address that resolves")}
    for ref in inv["references"]:
        result = results.get(ref["id"])
        status = result["status"] if result else "not_checked"
        if status == "found":
            for warning in result.get("warnings") or []:
                if warning.startswith("the record says"):          # "venue not checked" is only a note
                    out.append(_problem("reference_wrong_details", ref["line"],
                                        f"reference {_label(ref)} exists but {warning}",
                                        "correct the entry from the real record, or cut it", _citing(inv, ref["id"])))
            continue
        if ref["id"] in left_to_file:              # the reviewers' answer on its file decides
            continue
        kind, what, fix = kinds.get(status, ("reference_not_checked", "could not be checked",
                                             "run paper references again when it can be reached"))
        note = f" ({result['note']})" if result and result.get("note") else ""
        out.append(_problem(kind, ref["line"], f"reference {_label(ref)} {what}{note}", fix,
                            _citing(inv, ref["id"])))
    return out


def _find(st, source, words: str):
    """('exact'|'edited'|None, every match)."""
    tries = [words]
    if words.rstrip(" ,.;:") != words:
        tries.append(words.rstrip(" ,.;:"))
    for text in tries:
        matches = st.find_quote(source, text)
        if matches:
            return "exact", matches
    if re.search(r"\.\.\.|\u2026|\[[^\]]*\]", words):
        for text in tries:
            match = st.find_marked_quote(source, text)
            if match:
                return "edited", [match]
    return None, []


_RAISED_OR_LOWERED = re.compile("[\u00b2\u00b3\u00b9\u2070-\u209f^]")


def _warnings(source, match) -> list:
    """Everything the tool noticed about where the words stand, in plain words."""
    out = [str(x) for x in match.notes]
    if not match.same_marks and not out:
        out.append("the quotation's marks or spacing differ from the source's")
    if match.continues:
        out.append(f"the source's number goes on past the quotation: {match.continues}")
    if _RAISED_OR_LOWERED.search(match.context):
        out.append("the source has raised or lowered text here; compare it with the quotation")
    if source.unread:
        out.append(f"part of this source could not be read: {source.unread}")
    if match.page in source.doubtful or match.page in source.broken:
        out.append("text on this page of the source could not be read for certain")
    if not match.whole_sentence:
        out.append("the quotation may be only part of a sentence; read what stands around it")
    return out


def _quote_passages(st, source, how: str, matches: list, label: str) -> list:
    """What a reviewer needs to judge one quotation against one source, for each place it stands."""
    if how == "edited":
        marked = matches[0]
        note = "the paper's quotation leaves out or changes words; this is not the source's exact wording"
        if marked.omitted:
            note += ". Left out: " + "; ".join(" ".join(str(x).split()) for x in marked.omitted)
        places = [(marked.pieces[0], " ... ".join(p.text for p in marked.pieces), " ".join(marked.context.split()),
                   [note] + [w for p in marked.pieces for w in _warnings(source, p)])]
    else:
        places = [(m, m.text, " ".join(m.context.split()), _warnings(source, m)) for m in matches[:5]]
    out = []
    for match, matched, sentence, warnings in places:
        before, after, lead = match.before, match.after, match.lead
        if len(matches) > 1:
            warnings = warnings + [f"the words stand in {len(matches)} places in this source"]
        out.append({"for": label, "matched": matched, "passage": sentence, "before": before, "after": after,
                    "list_introduced_by": lead,
                    "heading": " > ".join(match.heading_path or ()), "warnings": list(dict.fromkeys(warnings)),
                    "context": "\n".join(filter(None, [lead, before, _context(source, match), after]))})
    return out


def _cited_at(inv: dict, cite: dict) -> str:
    """The paragraph that holds a citation, its mark pointed out: a pointer into the paper's text."""
    def marked(text, c):
        return f"{text[:c['start']]}>>> {text[c['start']:c['end']]} <<<{text[c['end']:]}"

    texts = {p["paragraph"]: p["text"] for p in inv["paragraphs"]}
    if cite.get("paragraph") not in texts:           # a note nothing points to
        return f">>> {cite['sentence']} <<<"
    here = marked(texts[cite["paragraph"]], cite)
    same = [c["id"] for c in inv["citations"]
            if c.get("paragraph") in texts and marked(texts[c["paragraph"]], c) == here]
    return here if len(same) < 2 else f"{here} (the {same.index(cite['id']) + 1} of {len(same)} such places)"


def _quote_items(inv: dict, loaded: dict, quote_records: dict) -> list:
    """One "is it used fairly?" item for every cited quotation found in its source."""
    st = _module("source_text")
    cites = {c["id"]: c for c in inv["citations"]}
    items = []
    for quote in inv["quotes"]:
        found = quote_records[quote["id"]]["in"]
        near = [cites[i] for i in quote["citation_ids"] if i in cites]
        order = [r for r in dict.fromkeys(r for c in near for r in c["reference_ids"]) if r in found]
        entries = []
        for number, rid in enumerate(order, 1):
            how, matches = _find(st, loaded[rid], quote["text"])
            label = next(c["text"] for c in near if rid in c["reference_ids"])
            entries += [{**e, "source": number} for e in _quote_passages(st, loaded[rid], how, matches, label)]
        if not entries:
            continue
        key = _key("quotation", [quote["sentence"], quote["text"], inv["text"], WHOLE_SOURCES], entries,
                   [loaded[r].sha256 for r in order])
        items.append({"key": key, "line": quote["line"], "citation_ids": [c["id"] for c in near],
                      "reference_ids": sorted(order), "sources": order, "kind": "quotation", "claim": quote["sentence"],
                      "quotation": quote["text"], "text": inv["text"], "passages": entries})
    return items


def _check_quotes(inv: dict, loaded: dict, marks: dict):
    """(one record per quotation, problems)."""
    st = _module("source_text")
    cites = {c["id"]: c for c in inv["citations"]}
    refs = {r["id"]: r for r in inv["references"]}
    records, problems = {}, []
    for quote in inv["quotes"]:
        record = records[quote["id"]] = {"id": quote["id"], "line": quote["line"], "text": quote["text"],
                                         "in": {}, "status": "not_checked"}
        near = [cites[i] for i in quote["citation_ids"] if i in cites]
        if not near:
            if quote["title"]:
                record["status"] = "title of a listed work"
            elif quote["id"] in marks:
                record["status"] = f"marked not a source quotation: {clean(marks[quote['id']])}"
            continue
        wanted = list(dict.fromkeys(r for c in near for r in c["reference_ids"]))
        for rid in wanted:
            if rid in loaded:
                how, matches = _find(st, loaded[rid], quote["text"])
                if how == "exact":
                    record["words"] = matches[0].text
                    record["in"][rid] = {"how": how, "text": record["words"],
                                         "same_marks": any(m.same_marks for m in matches),
                                         "typed_plain": all(st.NOTE_PLAIN in m.notes for m in matches)}
                elif how:              # words were left out or changed: never exact
                    record["words"] = quote["text"]
                    record["in"][rid] = {"how": how, "text": quote["text"]}
        ids = quote["citation_ids"]
        shown = f"\"{quote['text']}\""
        before = records.get(quote.get("continues"))
        if before and record["in"] and before["in"]:
            follows = any(
                rid in before["in"] and any(0 <= later.block_index - earlier.block_index <= 1
                                            for earlier in st.find_quote(loaded[rid], before["words"])
                                            for later in st.find_quote(loaded[rid], record["words"]))
                for rid in record["in"])
            if not follows:
                record["status"] = "not continuous with the part before it"
                problems.append(_problem(
                    "quote_not_continuous", quote["line"],
                    f"quotation {shown} does not follow the part before it in the source",
                    "quote the passages separately", ids))
                continue
        if record["in"]:
            unedited = [v for v in record["in"].values() if v["how"] == "exact"]
            found = [v for v in unedited if not v["typed_plain"]]
            record["status"] = ("exact" if found else st.NOTE_PLAIN if unedited
                                else "found with marked edits")
            notes = []
            if found and not any(v["same_marks"] for v in found):
                notes.append("same words, different spacing or quote marks")
            record["note"] = ". ".join(notes)
            continue
        elsewhere = [rid for rid, source in loaded.items() if rid not in wanted and _find(st, source, quote["text"])[0]]
        if elsewhere:
            record["status"] = "in another source"
            problems.append(_problem(
                "quote_wrong_source", quote["line"],
                f"quotation {shown} is not in the cited source; it is in {', '.join(_label(refs[r]) for r in elsewhere if r in refs)}",
                "cite that source instead, or cut the quotation", ids))
        elif wanted and all(r in loaded for r in wanted):
            record["status"] = "not found"
            hint = ""
            for rid in wanted:
                near_match = st.closest(loaded[rid], quote["text"])
                passage = getattr(near_match, "passage", None) or getattr(near_match, "text", None)
                if passage:
                    hint = f" The closest words there are: \"{passage}\""
                    break
            problems.append(_problem("quote_not_found", quote["line"],
                                     f"quotation {shown} is not in the cited source.{hint}",
                                     "quote exactly, reword without quotation marks, or cut", ids))
        # Otherwise the source is missing, which is reported for the citation itself.
    return records, problems


def _context(source, match) -> str:
    """The passage's own paragraph and its neighbours, taken from the source."""
    index = match.block_index
    last = index if match.end_block is None else match.end_block
    return "\n".join(b.text for b in source.blocks[max(0, index - 1):last + 2])


def _passage_entry(st, source, words: str, label: str):
    matches = st.find_quote(source, words)
    if not matches:
        return None
    match = matches[0]
    return {"for": label, "passage": match.text, "context": _context(source, match),
            "section": " > ".join(match.heading_path or ())}


def _claim_items(inv: dict, loaded: dict, quote_records: dict, rows: dict):
    """(review items, problems, warnings). Nothing is cleared here: reviewers judge every item."""
    st = _module("source_text")
    refs = {r["id"]: r for r in inv["references"]}
    items, problems = [], []
    used = set()
    for cite in inv["citations"]:
        needs, complete = [], True
        for rid in cite["reference_ids"]:
            used.add((cite["id"], rid))
            quoted = [quote_records[q] for q in cite["quote_ids"]]
            given = rows.get((cite["id"], rid), [])
            if rid not in loaded:
                complete = False
                continue
            # The source's words for a quotation the tool found count as a passage.
            exact = [e for q in quoted if rid in q["in"]          # as the quotation's own item shows them
                     for e in _quote_passages(st, loaded[rid], *_find(st, loaded[rid], q["text"]), cite["text"])]
            needs += [{**e, "rid": rid} for e in exact]
            if not given and not exact:
                complete = False
                problems.append(_problem(
                    "no_passage", cite["line"],
                    f"citation {cite['text']} ({cite['id']}) needs the passage in {_label(refs[rid])} that supports: "
                    f"{cite['sentence']}", "add the source's exact words to passages.json, reword, or cut",
                    [cite["id"]]))
                continue
            for words in given:
                entry = _passage_entry(st, loaded[rid], words, cite["text"]) \
                    if len(words.split()) >= MIN_PASSAGE_WORDS else None
                if entry is None:
                    complete = False
                    problems.append(_problem(
                        "passage_not_found", cite["line"],
                        f"the passage given for {cite['text']} is not {MIN_PASSAGE_WORDS} or more exact words from "
                        f"{_label(refs[rid])}: \"{words}\"", "copy the words exactly from the source", [cite["id"]]))
                else:
                    needs.append({**entry, "rid": rid})
        if needs and complete:
            entries = list({(e["rid"], e["passage"]): e for e in needs}.values())
            order = list(dict.fromkeys(e["rid"] for e in entries))
            entries = [{**{k: v for k, v in e.items() if k != "rid"}, "source": order.index(e["rid"]) + 1}
                       for e in entries]
            claim = _cited_at(inv, cite)
            entry = [refs[r]["raw"] for r in order] if cite.get("style") == "mention" else []
            key = _key("claim", [claim, inv["text"], WHOLE_SOURCES, *entry], entries, [loaded[r].sha256 for r in order])
            items.append({"key": key, "line": cite["line"], "citation_ids": [cite["id"]], "at": cite["sentence"],
                          "reference_ids": sorted(cite["reference_ids"]), "sources": order, "claim": claim, "text": inv["text"],
                          "passages": entries, **({"named_work": entry} if entry else {})})
    warnings = [f"passages.json names {c} with {r}, which the paper does not cite together"
                for c, r in rows if (c, r) not in used]
    return items + _quote_items(inv, loaded, quote_records), problems, warnings


def _verdicts(work: Path) -> dict:
    """The history of every verdict, and which answer file each side last gave."""
    data = _read_json(work / "review" / "verdicts.json", {"history": []})
    if not isinstance(data, dict) or not isinstance(data.get("history"), list):
        raise BadInput("review/verdicts.json is not a verdict history")
    data.setdefault("files", {})
    data.setdefault("same_file_refused", [])
    return data


# Part of every approval: the reviewer had the full source. One given on passages alone does not carry over.
WHOLE_SOURCES = "whole sources"
INSTRUCTIONS = """# Reviewer {who}

You are checking whether sources say what a paper says they say. Use only the text in
the files named below. Do not use memory, the web or other files.

Who may review: reviewers A and B should be different models from different companies
where possible. The agent that wrote the paper must not be a reviewer. Do not read the
other reviewer's files or answers.

Your files:
- INSTRUCTIONS_{who}.md, this page
- reading_{who}.json, the whole paper. You answer in read_{who}.json
- {packets}, the claims to judge. You answer in answers_{who}.json
- source_{who}_R-....txt, the full text of each cited source. An item's "source_files" names its own

{stance}

## The claims (answers_{who}.json)

A packet has "paper", the whole paper's text as written with its tables, lists, captions and
notes, and "items" to be judged against it. An item's "claim" is the paragraph that holds one
citation, with the mark you are judging >>> like this <<<. It only shows you where to look.
Find the mark, read its section and every heading above it, and use the rest of the paper
when a word there decides the meaning.

The question: do the passages support everything the paper credits to this source at this
mark? That includes what a heading, a table's header row or a list's lead-in says about it, and
who or what words like "they" or "it" refer to. What the paper credits to another mark, or
plainly states as its own finding, is not this source's to support. If you cannot tell, count
it as credited to this mark. Where the mark names several sources, each must support it. Each
passage carries its surrounding text.

A passage is only the part someone picked out. Before you say "supported" or "fair", open the
item's source file and find the passage there. Read its whole section and what introduces it, and
all of a short source. In a long one, also search for the passage's main words and names, and read
the opening and the conclusion. Look for any place, near or far, where the source calls the
passage false, limits it, or gives it as someone else's view. If there is one and the paper does
not say so, answer "not_supported" or "misleading" and quote that place under "problem".

An item with "named_work" marks an author's name, not a citation. The paper names a listed author
again, and its writer says it means the reference entry in "named_work". Judge everything the
marked sentence says of that author or that work. Also answer "not_supported" if the name could
be another person, or if a reader could not tell which of the author's works is meant.

An item of kind "work" is a different question. Its claim is a whole reference entry, shown
beside the number of words in the file and the file's opening and closing. Is the file that
work, with those authors, title, year and place of publication? Answer
{{"id": "...", "verdict": "yes"}}, "no" or "silent".
- "no": the entry names a book, journal or conference that the file contradicts, or another
  author, title or year; or the file is notes, a summary, an extract, a catalog or shop page,
  a review of the work, a reply to it, another work that only names it, or far too short.
- "silent": it is the work, but the file says nothing about the journal, conference, book or
  proceedings that the entry names. Where the record does not confirm that venue either, a
  silent file cannot establish it.
An item with "no_named_author" is an entry that names no author, so the tool checked none. Look
through its source file for who wrote it: a byline, an "about the author" note, a credit at the
end. If a person or body is given as its author and the entry does not name them, answer "no" and
give the name under "problem".

An item of kind "book" gives a whole reference entry and two names, the one the entry uses and
the one on the record. Do they name the same journal, book or conference? Answer "yes" or "no".
Say "no" if you are not sure: another year, edition, series or volume is not the same.

Answer "not_supported" if any of these is true:
- the claim adds a detail the source does not give
- the claim is broader than the source
- only part of the claim is supported
- the claim reverses the source, or a "not", "only" or "except" is lost
- a view the source reports from someone else is given as the author's own
- the source rejects, corrects or limits the passage anywhere else, and the paper does not say so
- the claim is stronger or more certain than the source
- a name, number, date or place is changed
- a quotation has the right words but is cut from a sentence that limits or reverses them

## Quotations (items with "kind": "quotation", in the same files)

The tool has only checked that the words are in the source. Against the whole paper, judge
whether the paper uses them fairly: "claim" is its sentence, "quotation" what it quotes. A
passage has the "matched" words, their source sentence, what stands "before" and "after", the
"heading", "list_introduced_by" and "warnings": check each. A "Myth" heading changes a sentence.

Answer "fair" or "misleading", with evidence words. Two examples of "misleading":
- A "not" is cut off. The source says "The drug did not reduce mortality." and the paper
  says the drug did "reduce mortality".
- A view the source rejects is quoted as its own. The source says "Some say that the
  drug cures fevers. This is false." and the paper says the source writes "the drug
  cures fevers".
Also "misleading": the paper frames the words as their opposite, drops a limit ("in
mice", "at most"), or a raised or lowered number is lost (10 for 10 to the power 5).

## Answers

Answer every item exactly once, as a JSON list:

    [{{"id": "...", "verdict": "supported" or "not_supported" ("fair" or "misleading" for a quotation),
       "evidence": ["exact words copied from a passage or its context"],
       "problem": "what is wrong, or empty"}}]

"supported" needs evidence words copied exactly, at least four words. Passages carry a
"source" number: where an item has more than one source, give one evidence string from
each. Without that the item is not checked.

## Reading the whole paper (read_{who}.json)

reading_{who}.json holds the paper by paragraph, and a list of held items. "text" is the
paragraph as it reads. "raw" (the file exactly as written) and "also" (link addresses,
alt text, comments, charts, drawings, field codes, headers and footers) hold everything
else in the file. Read them too. "already_answered" is for context only.

1. For every paragraph in "paragraphs", list every place that names or leans on a
   source, a person's finding or view, a study, a book, a link or a quotation. Copy the
   exact words, the shortest that name it: "Marlow" or "Marlow argues", never "the chants
   that Marlow". List them whether or not a citation is beside
   them. A paragraph with none gets an empty list. In a "reference_entry" paragraph, list
   only sources named there other than the entry itself.
2. Answer every held item "source" or "not_a_source". Say "source" if it names, cites,
   quotes or leans on anyone or anything outside the paper, or if you are unsure.

For a short name or a person or work reported by a cited source, use "supported_by"
only when you can identify the precise entry in that paragraph's "citations" and the
source supports the whole sentence, including who said what. A name found somewhere
in the file is not enough. Read the full source as for a claim. Copy the three identifiers
from one entry and at least four exact evidence words from its passage or context.
Use enough visible words to locate one occurrence. For example, in "sources" write

    {{"words": "the port history", "answer": "supported_by", "citation_id": "C-...",
      "reference_id": "R-...", "claim_key": "...", "evidence": "exact supporting words here"}}

For a held name, replace "words" with the held item's "id" and give the same link in
the held answer. If listed in both places, answer both. Each reviewer must independently
identify the same occurrence, mark and entry. Never use this for an uncited quotation.
If support is missing or unclear, list plain words, answer "source" for a held item,
and refuse the corresponding claim with "not_supported".

On a reissued paragraph, "review_words" shows exact excerpts from the paper to check
again. Answer every excerpt in "sources", even when one includes another. Read the
whole paragraph as before. An excerpt alone tells you nothing about its support.

The answer "listed_source_no_new_claim" is only for naming an author again in
discussion, when the paper cites that author properly elsewhere and this place says
nothing new about the work, or when the sentence gives what another cited source says of
that author and carries that source's citation. Three examples:
- "Set Marlow beside this." only names her again: {{"words": "Marlow", "answer": "listed_source_no_new_claim"}}
- "Keller reports that Marlow never saw the chants [4]." with [4] Keller's book: Marlow is
  only named inside Keller's account, so she gets the same answer.
- "Marlow argues that the chants were tools." is a claim about her work and still needs a
  citation: list it as plain words, "Marlow argues".

    {{"reviewer": "{who}",
      "paragraphs": [{{"paragraph": 1, "sources": ["exact words"]}}],
      "held": [{{"id": "H-...", "answer": "not_a_source"}}]}}
"""
STANCES = {"A": "Your job: find the exact words that support every part of the claim. If any part has none, "
                "it is not supported.",
           "B": "Your job: try to break the claim. Look for any way the source says less than, or other than, "
                "the claim. Call it supported only when you cannot."}


def _held(inv: dict, marks: dict) -> list:
    """The held items, with the reason a person gave for marking a quotation."""
    return [{**h, "why": h["why"] + (f"; marked not a source quotation: {clean(marks[h['quote_id']])}"
                                     if h.get("quote_id") in marks else "")} for h in inv["held"]]


def _para_key(paragraph: dict) -> str:
    """Changes when anything a reviewer is shown for this paragraph changes."""
    raw = [line for line in paragraph.get("raw", "").split("\n")
           if line.strip() and not pi._REF_HEADING.match(line.strip(" #*_"))]
    return hashlib.sha256(json.dumps([paragraph["text"], raw, paragraph.get("also", [])]).encode()).hexdigest()


def _answered(history: list, who: str):
    """(paragraphs reviewer *who* has read, held items answered), over every reading."""
    mine = [h for h in history if h["reviewer"] == who]
    return ({k for h in mine for k in h["read"]}, {i: a for h in mine for i, a in h["held"].items()})


def _instructions(work: Path, who: str) -> None:
    review = work / "review"
    names = ", ".join(sorted(p.name for p in review.glob(f"packet_{who}_*.json"))) \
        or f"packet_{who}_*.json (none waiting)"
    (review / f"INSTRUCTIONS_{who}.md").write_text(
        INSTRUCTIONS.format(who=who, stance=STANCES[who], packets=names), encoding="utf-8")


def _attribution_targets(inv: dict, items: list) -> dict:
    """Only marks printed in this paragraph, with each entry's own claim evidence."""
    entries = {r["id"]: r["raw"] for r in inv["references"]}
    marks = {c["id"]: c for c in inv["citations"] if c.get("style") != "mention"
             and "paragraph" in c and not c.get("missing")}
    targets = {}
    for item in items:
        if item.get("kind", "claim") != "claim" or len(item["citation_ids"]) != 1:
            continue
        mark = marks.get(item["citation_ids"][0])
        if not mark:
            continue
        for index, rid in enumerate(item["sources"], 1):
            if rid not in mark["reference_ids"]:
                continue
            passages = [p for p in item["passages"] if p["source"] == index]
            target = {"citation_id": mark["id"], "reference_id": rid, "claim_key": item["key"],
                      "mark": mark["text"], "entry": entries[rid], "passages": passages}
            targets.setdefault(mark["paragraph"], {})[tuple(target[k] for k in LINK_FIELDS)] = target
    return targets


def _write_reading(work: Path, inv: dict, items: list | None = None) -> dict:
    review = work / "review"
    history = _readings(work)["history"]
    targets = _attribution_targets(inv, _claims(work, inv)[0] if items is None else items)
    agreed, pending = _attribution_agreement(inv, history, targets)
    # A new paragraph answer replaces the old one. Repeat every relevant span
    # in paper order, without copying either reader's answer or evidence.
    excerpts = {}
    for n, words, hid in agreed | pending["A"] | pending["B"]:
        if not hid:
            excerpts.setdefault(n, set()).add(words)
    held = [{k: h[k] for k in ("id", "paragraph", "text", "why")} for h in _held(inv, _marks(work))]
    review.mkdir(parents=True, exist_ok=True)
    wanted = {}
    for who in "AB":
        read, answered = _answered(history, who)
        for _, _, hid in pending[who]:
            answered.pop(hid, None)
        due = {n for n, _, _ in pending[who]}
        new, old = [], []
        for p in inv["paragraphs"]:
            entry = {k: p[k] for k in ("paragraph", "kind", "text", "raw", "also") if k in p}
            if p["paragraph"] in due:
                read.discard(_para_key(p))
                spans = {s for words in excerpts.get(p["paragraph"], ()) for s in _spans(p["text"], words)}
                if spans:
                    entry["review_words"] = [p["text"][a:b] for a, b in sorted(spans)]
            if p["paragraph"] in targets and _para_key(p) not in read:
                entry["citations"] = [{**t, "file": _source_name(who, t["reference_id"])}
                                      for t in targets[p["paragraph"]].values()]
            (old if _para_key(p) in read else new).append(entry)
        wanted[who] = {t["reference_id"] for p in new for t in p.get("citations", [])}
        _write_json(review / f"reading_{who}.json",
                    {"reviewer": who, "answer_file": f"read_{who}.json", "paragraphs": new,
                     "held": [h for h in held if h["id"] not in answered],
                     "not_shown_to_reviewers": inv["not_shown"], "already_answered": old})
    return wanted


def _source_name(who: str, rid: str) -> str:
    return f"source_{who}_{rid}.txt"


def _write_sources(review: Path, who: str, wanted: set, loaded: dict) -> None:
    """The full text of each source this reviewer still has to judge something against, and no other."""
    for path in review.glob(f"source_{who}_*.txt"):
        path.unlink()
    for rid in wanted:
        (review / _source_name(who, rid)).write_text(_whole_text(loaded[rid]), encoding="utf-8")


def _pending(history: list, content: dict, who: str) -> list:
    """The items reviewer *who* still has to judge."""
    latest: dict = {}
    for h in history:
        if h["verdict"] in STORED:
            latest[h["item"], h["reviewer"]] = h["name"].strip().casefold()
    return [k for k in content if (k, who) not in latest or latest.get((k, "A")) == latest.get((k, "B"))]


def _write_packets(work: Path, items: list, loaded: dict, reading_sources: dict | None = None) -> bool:
    """Ask each reviewer only for what is unanswered; leave a packet alone while it still fits."""
    review = work / "review"
    old = _read_json(review / "key.json", {})
    text = next((i["text"] for i in items if "text" in i), "")     # one paper, given once in each packet
    content = {i["key"]: {**{k: i[k] for k in ("kind", "claim", "names", "named_work", "no_named_author", "quotation", "words", "passages", "sources") if k in i},
                          **({"paper": _paper_key(text)} if "text" in i else {})} for i in items}
    cited = {i["key"]: i["reference_ids"] for i in items}
    history = _verdicts(work)["history"]
    same = old.get("items") == content and old.get("references") == cited
    key = {"items": content, "references": cited}
    shuffle = random.SystemRandom().shuffle
    wrote = False
    review.mkdir(parents=True, exist_ok=True)
    for who in "AB":
        reading = reading_sources[who] if reading_sources else set()
        pending = _pending(history, content, who)
        held = old.get(who) or {}
        if same and set(pending) <= set(held.values()):
            key[who] = held
            asked = held.values() if pending else ()     # a packet is answered whole, so all its sources stay
            _write_sources(review, who, reading | {r for k in asked for r in content[k].get("sources", ())}, loaded)
            continue
        if not old:                    # the first packets, or a --fresh run: everything
            pending = list(content)
        _write_sources(review, who, reading | {r for k in pending for r in content[k].get("sources", ())}, loaded)
        for path in review.glob(f"packet_{who}_*.json"):
            path.unlink()
        shuffle(pending)
        key[who], rows = {}, []
        for item_key in pending:
            opaque = secrets.token_hex(5)
            key[who][opaque] = item_key
            item = content[item_key]
            rows.append({"id": opaque, **{k: v for k, v in item.items() if k not in ("paper", "sources")}})
            if "sources" in item:
                rows[-1]["source_files"] = [{"source": n, "file": _source_name(who, rid)}
                                            for n, rid in enumerate(item["sources"], 1)]
        for n in range(0, len(rows), PACKET_SIZE):
            _write_json(review / f"packet_{who}_{n // PACKET_SIZE + 1}.json",
                        {"reviewer": who, "answer_file": f"answers_{who}.json", "paper": text,
                         "items": rows[n:n + PACKET_SIZE]})
        wrote = True
    for who in "AB":
        _instructions(work, who)
    _write_json(review / "key.json", key)
    return wrote


def _evidence_in(evidence, item: dict) -> bool:
    """Four or more words, copied from each source the item rests on."""
    st = _module("source_text")
    given = [evidence] if isinstance(evidence, str) else evidence if isinstance(evidence, list) else []
    wanted = [st.fold(e).strip() for e in given
              if isinstance(e, str) and len(squash(e).split()) >= MIN_EVIDENCE_WORDS]
    sources: dict = {}
    for p in item["passages"]:
        sources.setdefault(p.get("source", 1), []).extend((st.fold(p["passage"]), st.fold(p["context"])))
    return bool(sources) and all(
        any(re.search(r"(?<!\w)" + re.escape(want) + r"(?!\w)", text) for want in wanted for text in texts)
        for texts in sources.values())


# ---- commands --------------------------------------------------------------

def cmd_inventory(args) -> int:
    work = Path(args.work)
    try:
        inv = pi.build(args.paper)
    except pi.InputError as exc:
        raise BadInput(str(exc)) from None
    _write_json(work / "inventory.json", inv)
    _count(work, "inventory")
    cites = inv["citations"]
    missing = sum(1 for c in cites if c["missing"])
    matched = len(cites) - missing
    print(f"{len(cites)} citations: {matched + missing} accounted for "
          f"({matched} matched to a reference entry, {missing} with an entry missing)")
    print(f"{len(inv['quotes'])} quotations, {len(inv['references'])} reference entries")
    for c in cites:
        print(f"  {c['id']}  {inv['place']} {c['line']}  {c['text']} -> {', '.join(c['reference_ids']) or 'NO ENTRY'}")
    for q in inv["quotes"]:
        print(f"  {q['id']}  {inv['place']} {q['line']}  \"{q['text']}\"")
    for r in inv["references"]:
        print(f"  {r['id']}  {inv['place']} {r['line']}  {r['raw']}")
    for n in inv["named_without_citation"]:
        print(f"names a listed author without a citation (not checked), {inv['place']} {n['line']}: {n['sentence']} "
              f"[{', '.join(n['ids'])}]")
    for n in inv["not_citations"]:
        print(f"read as not a citation, {inv['place']} {n['line']}: {n['text']} ({n['why']})")
    for p in inv["problems"]:
        print(f"PROBLEM {inv['place']} {p['line']}: {p['what']}")
    for w in inv["warnings"]:
        print(f"warning {inv['place']} {w['line']}: {w['what']}")
    print(f"Saved {work / 'inventory.json'}")
    return 1 if inv["problems"] else 0


def cmd_references(args) -> int:
    work = Path(args.work)
    inv = _current(work)
    refs_mod = _module("references")
    results = {}
    for ref in inv["references"]:
        try:
            parsed, _ = refs_mod.parse_references(ref["raw"])
            result = refs_mod.check_reference(parsed[0])
            results[ref["id"]] = {"status": result.status, "note": result.note,
                                  "record": result.record, "kind": parsed[0].kind,
                                  "digital_url": result.digital_url, "warnings": list(result.warnings),
                                  "subtitle_unconfirmed": bool(getattr(result, "subtitle_unconfirmed", False)),
                                  "needs_file_proof": bool(getattr(result, "needs_file_proof", False)),
                                  "book_name": getattr(result, "book_name", None),
                                  "no_author": bool(getattr(result, "no_author", False)),
                                  "venue_unread": result.status == "found"
                                  and refs_mod.venue_unread(parsed[0], result.record or {}),
                                  "sources_tried": [str(s) for s in result.sources_tried]}
        except Exception as exc:  # unreachable or broken lookups are never a pass
            results[ref["id"]] = {"status": "not_checked", "note": str(exc), "digital_url": None,
                                  "sources_tried": []}
        print(f"{ref['id']}  {results[ref['id']]['status']}  {ref['raw']}")
    _save_step(work, "references", inv, results=results)
    return 1 if any(r["status"] != "found" for r in results.values()) else 0


def _literal_address(host: str):
    """The address a host spells out, including old forms such as 127.1; else None."""
    try:
        address = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        if not re.fullmatch(r"(?:0x[0-9a-f]*|\d+)(?:\.(?:0x[0-9a-f]*|\d+)){0,3}", host):
            return None
        try:
            address = ipaddress.ip_address(socket.inet_aton(host))
        except OSError:
            return ipaddress.ip_address("0.0.0.0")            # numeric but not an address: refuse
    return getattr(address, "ipv4_mapped", None) or address


def _public_url(url: str) -> bool:
    """A web address that does not point into this machine or a private network.

    Behind a proxy the proxy looks names up, so no lookup is made here; without
    one every address the name resolves to must be public.
    """
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").rstrip(".").lower()
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not host:
        return False
    address = _literal_address(host)
    if address is not None:
        return address.is_global and not address.is_multicast
    if "." not in host or host.endswith((".localhost", ".local", ".internal", ".home.arpa")):
        return False
    if urllib.request.getproxies().get(parts.scheme) and not urllib.request.proxy_bypass(host):
        return True
    try:
        found = socket.getaddrinfo(host, None)
    except OSError:
        return False
    return all(ipaddress.ip_address(a[4][0].split("%")[0]).is_global for a in found)


class _PublicRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _public_url(newurl):
            raise OSError("redirected to an address that is not public")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str) -> tuple[bytes, str, str]:
    """(bytes, content type, the address they came from) for a public web address."""
    if not _public_url(url):
        raise OSError("not a public http or https address")
    opener = urllib.request.build_opener(_PublicRedirects)
    request = urllib.request.Request(url, headers={"User-Agent": "concordance-paper-check"})
    try:
        with opener.open(request, timeout=30) as response:
            data = response.read(MAX_DOWNLOAD + 1)
            kind = response.headers.get_content_type()
            final = response.geturl()
    except http.client.HTTPException as exc:
        raise OSError(f"the reply was cut off: {exc}") from None
    if len(data) > MAX_DOWNLOAD:
        raise OSError("the file is too large")
    return data, kind, final


class NotFullText(OSError):
    pass


_ARCHIVE_ITEM = re.compile(r"(?i)^https?://(?:www\.)?archive\.org/(?:details|stream)/([^/?#]+)")


def _download(url: str) -> tuple[bytes, str, str]:
    """(bytes, file ending, final address). An Internet Archive item gives its full text file."""
    item = _ARCHIVE_ITEM.match(url)
    if item:
        name = item[1]
        try:
            listing = json.loads(_open(f"https://archive.org/metadata/{name}")[0])
            files = [str(f.get("name", "")) for f in listing.get("files", [])]
            text = next((f for suffix in ("_djvu.txt", ".txt") for f in files if f.endswith(suffix)), None)
            if not text:
                raise NotFullText("not the full text: the Internet Archive item lists no full text file")
            url = f"https://archive.org/download/{name}/{urllib.parse.quote(text)}"
            data, kind, final = _open(url)
        except NotFullText:
            raise
        except (OSError, ValueError, AttributeError) as exc:
            raise NotFullText(f"not the full text: the Internet Archive text could not be had ({exc})") from None
        if kind != "text/plain":
            raise NotFullText("not the full text: the Internet Archive did not give a text file")
        return data, ".txt", url
    data, kind, final = _open(url)
    ending = {"application/pdf": ".pdf", "text/html": ".html", "application/xhtml+xml": ".html",
              "text/plain": ".txt", "text/markdown": ".md"}.get(kind)
    if not ending:
        raise OSError(f"the address gives {kind}, which has no readable text")
    return data, ending, final


# Pages that describe, list or sell works. As a web page they are never the work.
_NEVER = re.compile(r"""(?ix)^(?:www\.|m\.)?(?:
    archive\.org | openlibrary\.org | books\.google(?:\.[a-z]+)+ | (?:dx\.)?doi\.org | hdl\.handle\.net |
    pubmed\.ncbi\.nlm\.nih\.gov | semanticscholar\.org | researchgate\.net | philpapers\.org |
    (?:search\.)?worldcat\.org | catalog\.hathitrust\.org | jstor\.org | (?:papers\.)?ssrn\.com |
    goodreads\.com | amazon(?:\.[a-z]+)+ | bookshop\.org | barnesandnoble\.com | abebooks(?:\.[a-z]+)+ |
    waterstones\.com | ebay(?:\.[a-z]+)+ )$""")
_NEVER_PATH = re.compile(r"(?i)^(?:www\.)?(?:arxiv\.org/abs/|ncbi\.nlm\.nih\.gov/pubmed|"
                         r"gutenberg\.org/ebooks/\d+/?$|google(?:\.[a-z]+)+/books)")
# Sites whose pages count only when the page itself is what the paper cites.
_ITSELF_ONLY = re.compile(r"(?i)(?:^|\.)(?:wikipedia\.org|github\.com|youtube\.com|youtu\.be)$")
_BARRIER = re.compile(r"(?i)\b(sign in to (?:access|continue|read|view)|log ?in to (?:access|continue|read|view)|"
                      r"access through your (?:institution|library)|purchase (?:access|this article|pdf)|"
                      r"buy (?:this article|article|chapter)|add to (?:cart|basket)|get full access|"
                      r"subscribe to (?:read|continue)|verify (?:that )?you are (?:a )?human|are you a robot|"
                      r"complete the captcha|access denied|enable javascript|just a moment)\b")
def _page_is_cited(url: str, ref: dict, result: dict) -> bool:
    """Is this web page itself the thing cited, rather than a page about it?"""
    record = result.get("record") or {}
    return bool(ref["url"]) and pi._norm_url(url) == pi._norm_url(ref["url"]) \
        and result.get("kind") in ("web", "video", "repository") \
        and record.get("source") in ("web page", "video site")


def _refusal(source, ending: str, data: bytes, url: str, final: str, ref: dict, result: dict) -> str:
    """Why a downloaded file cannot be taken for the work itself; "" when it can."""
    text = " ".join(block.text for block in source.blocks)
    words = len(text.split())
    cited = _page_is_cited(url, ref, result)
    if ending == ".html":
        parts = urllib.parse.urlsplit(final)
        host = (parts.hostname or "").lower()
        where = host + parts.path
        if _NEVER.match(host) or _NEVER_PATH.match(where):
            return f"{host} pages describe, list or sell works and are not the work"
        if _ITSELF_ONLY.search(host) and not cited:
            return f"this {host} page is not itself what the paper cites"
        # Publishers and archives mark the page that only describes a work.
        if words < 2500 and (b"citation_pdf_url" in data or b"citation_isbn" in data):
            return f"it is the page describing the work ({words} words), not the work"
        barrier = _BARRIER.search(text)
        # A long work may use these words; a short page using them is a gate or a landing page.
        if barrier and words < 5000:
            return f"it reads as a landing, sign-in, shop or block page (\"{barrier[0]}\")"
    return _too_short(words)


def _record(work: Path, rid: str, data: bytes, ending: str, origin: str, how: str, judge=None) -> None:
    """Keep one source file for a reference and record where it came from."""
    st = _module("source_text")
    sha = hashlib.sha256(data).hexdigest()
    folder = work / "sources"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{rid}-{sha[:8]}{ending}"
    manifest = _manifest(work)
    old = manifest.get(rid)
    existed = path.exists()
    path.write_bytes(data)
    try:
        source = st.load_source(path)
        why = judge(source) if judge else ""
        if why:
            raise NotFullText(why)
    except (st.SourceError, NotFullText) as exc:
        if not existed:
            path.unlink()
        raise (exc if isinstance(exc, NotFullText) else OSError(str(exc))) from None
    if old and Path(old["file"]).name != path.name:
        (folder / Path(old["file"]).name).unlink(missing_ok=True)
    manifest[rid] = {"file": f"sources/{path.name}", "from": origin, "how": how, "sha256": sha,
                     "words": sum(len(b.text.split()) for b in source.blocks), "rule": SOURCE_RULE,
                     "time": _now()}
    rejected = _rejected(work)
    rejected.pop(rid, None)
    _write_json(work / "sources.json", {"sources": manifest, "rejected": rejected})


def _rejected(work: Path) -> dict:
    return _read_json(work / "sources.json", {}).get("rejected", {})


def _reject(work: Path, rid: str, url: str, why: str) -> None:
    data = _read_json(work / "sources.json", {"sources": {}})
    data.setdefault("rejected", {})[rid] = {"url": url, "why": why, "time": _now()}
    _write_json(work / "sources.json", data)


def _fetch_source(work: Path, rid: str, ref: dict, result: dict, addresses: list) -> bool:
    """Keep the first address that gives the work itself."""
    for url in addresses:
        try:
            data, ending, final = _download(url)
            origin = url if _ARCHIVE_ITEM.match(url) is None else final
            def judge(source):
                why = _refusal(source, ending, data, url, final, ref, result)
                if why:
                    return f"not the full text: {why}"
                why = _not_the_work(source, ref, result)
                return f"not the full text: {WRONG_WORK}: {why}" if why else ""
            _record(work, rid, data, ending, origin, "downloaded", judge)
            print(f"Downloaded the text of {_label(ref)} from {origin}")
            return True
        except NotFullText as exc:
            _reject(work, rid, url, str(exc))
            print(f"Refused {url}: {exc}")
        except (OSError, ValueError) as exc:
            print(f"Could not download {url}: {exc}")
    return False


def cmd_sources(args) -> int:
    work = Path(args.work)
    inv = _current(work)
    refs = {r["id"]: r for r in inv["references"]}
    if args.add:
        rid, file = args.add
        path = Path(file)
        if rid not in refs:
            raise BadInput(f"no reference {rid} in this paper")
        if not args.origin or not args.origin.strip():
            raise BadInput('say where the file came from: --from "..."')
        if not path.is_file():
            raise BadInput(f"no such file: {path.name}")
        try:
            def judge(source):
                why = _not_the_work(source, refs[rid], _lookups(work).get(rid) or {},
                                    reports=args.reports, ending=path.suffix.lower())
                return f"{WRONG_WORK}: {why}" if why else ""
            _record(work, rid, path.read_bytes(), path.suffix.lower(), clean(args.origin), "supplied by hand", judge)
        except NotFullText as exc:
            print(f"Refused {clean(path.name)} for {_label(refs[rid])}: {exc}")
            return 1
        except OSError as exc:
            raise BadInput(f"cannot use {path.name}: {exc}") from None
        print(f"Recorded {path.name} for {_label(refs[rid])}, supplied by hand")
        return 0
    checked = (_read_json(work / "steps" / "references.json", {}) or {}).get("results", {})
    loaded, broken, loose = _sources(work, inv, args.reports)
    failed = False
    for rid, ref in refs.items():
        if not ref["cited"] or rid in loaded:
            continue
        result = checked.get(rid) or {}
        addresses = [result.get("digital_url"), ref["url"],
                     f"https://doi.org/{ref['doi']}" if ref["doi"] else None]
        if args.fetch and _fetch_source(work, rid, ref, result, list(dict.fromkeys(filter(None, addresses)))):
            continue
        failed = True
        why = broken[rid][1] if rid in broken else "no text recorded"
        print(f"No digital text for {_label(ref)}: {why}. "
              f"Add it: paper sources --add {rid} FILE --from \"where it came from\" --work {work}")
    for name in loose:
        failed = True
        print(f"Refused: sources/{name} has no record. Add it with --add, or remove it.")
    _save_step(work, "sources", inv)
    return 1 if failed else 0


def cmd_quotes(args) -> int:
    work = Path(args.work)
    inv = _current(work)
    loaded, _, _ = _sources(work, inv, args.reports)
    records, problems = _check_quotes(inv, loaded, _marks(work))
    _save_step(work, "quotes", inv, sources=_source_shas(work), quotes=list(records.values()))
    for r in records.values():
        print(f"{r['id']}  {r['status']}  \"{r['text']}\"")
    for p in problems:
        print(f"PROBLEM {p['line']}: {p['what']}")
    return 1 if problems or any(r["status"] == "not_checked" for r in records.values()) else 0


def _claims(work: Path, inv: dict, reports=None):
    loaded, _, _ = _sources(work, inv, reports)
    records, _ = _check_quotes(inv, loaded, _marks(work))
    items, problems, warnings = _claim_items(inv, loaded, records, _passage_rows(work))
    return _work_items(inv, loaded, _lookups(work)) + items, problems, warnings


def cmd_claims(args) -> int:
    work = Path(args.work)
    inv = _current(work)
    items, problems, warnings = _claims(work, inv, args.reports)
    _save_step(work, "claims", inv, sources=_source_shas(work), passages_sha256=_passages_sha(work))
    quoted = sum(i.get("kind") == "quotation" for i in items)
    works = sum(i.get("kind") == "work" for i in items)
    books = sum(i.get("kind") == "book" for i in items)
    print(f"{quoted} quotations, {len(items) - quoted - works - books} citations, {books} book names "
          f"and {works} source files ready "
          "for the two reviewers")
    for p in problems:
        print(f"PROBLEM {p['line']}: {p['what']}")
    for w in warnings:
        print(f"warning: {w}")
    return 1 if problems else 0


def cmd_packets(args) -> int:
    work = Path(args.work)
    inv = _current(work)
    items, *_ = _claims(work, inv, args.reports)
    _count(work, "packets")
    reading_sources = _write_reading(work, inv, items)
    print(f"{len(inv['paragraphs'])} paragraphs and {len(inv['held'])} held items for both reviewers to read "
          f"({work / 'review'}, reading_A.json and reading_B.json)")
    wrote = _write_packets(work, items, _sources(work, inv, args.reports)[0], reading_sources)
    if not items:
        print("Nothing for reviewers to judge yet.")
        return 0
    print(f"{len(items)} items {'written to' if wrote else 'unchanged in'} {work / 'review'}. "
          "Give each reviewer only its own files, the ones with _A or _B in their names.")
    return 0


def cmd_verdicts(args) -> int:
    work = Path(args.work)
    key = _read_json(work / "review" / "key.json")
    if not key or not key.get("items"):
        raise BadInput("there are no packets to answer; run paper packets first")
    rows = _read_json(Path(args.file))
    if not args.name.strip():
        raise BadInput("--name needs who ran this review")
    stored = _verdicts(work)
    sha = pi.sha256_file(args.file) if Path(args.file).is_file() else ""
    other = "B" if args.reviewer == "A" else "A"
    if sha and stored["files"].get(other) == sha:
        stored["same_file_refused"] = sorted({*stored["same_file_refused"], args.reviewer})
        _write_json(work / "review" / "verdicts.json", stored)
        raise BadInput(ONE_REVIEWER + " (this is the answer file the other reviewer gave)")
    if isinstance(rows, dict):
        rows = rows.get("verdicts", rows.get("items"))
    if not isinstance(rows, list):
        raise BadInput(f"{Path(args.file).name} is missing or is not a list of verdicts")
    args.name, args.model, args.company = clean(args.name), clean(args.model), clean(args.company)
    if not args.model or not args.company or not args.name:
        raise BadInput("--model and --company need the reviewer's model and the company that makes it")
    ids = key[args.reviewer]
    seen = [r.get("id") if isinstance(r, dict) else None for r in rows]
    if not all(isinstance(i, str) for i in seen) or sorted(seen) != sorted(ids):
        raise BadInput(f"reviewer {args.reviewer} must answer each of its {len(ids)} ids exactly once; nothing stored")
    for r in rows:
        allowed = ANSWERS.get(key["items"][ids[r["id"]]].get("kind"), STORED[:2])
        if r.get("verdict") not in allowed:
            raise BadInput(f'id {r["id"]}: verdict must be ' + " or ".join(f'"{a}"' for a in allowed)
                           + "; nothing stored")
    history = stored["history"]
    unchecked = 0
    for r in rows:
        item_key = ids[r["id"]]
        item = key["items"][item_key]
        evidence = r.get("evidence") if isinstance(r.get("evidence"), (str, list)) else ""
        verdict = STORED[ANSWERS.get(item.get("kind"), STORED).index(r["verdict"])]
        if verdict == "supported" and item.get("kind") not in ("work", "book") and not _evidence_in(evidence, item):
            verdict = "evidence_not_in_text"
            unchecked += 1
        history.append({"item": item_key, "kind": item.get("kind", ""), "claim": item["claim"],
                        "paper": item.get("paper", ""), "quotation": item.get("quotation", ""), "company": args.company.strip(),
                        "reference_ids": key.get("references", {}).get(item_key, []),
                        "passages": [p["passage"] for p in item["passages"]],
                        "reviewer": args.reviewer, "name": args.name.strip(),
                        "model": args.model.strip(), "verdict": verdict, "evidence": evidence,
                        "problem": clean(r.get("problem") or ""), "run": _RUN, "time": _now()})
    stored["files"][args.reviewer] = sha
    stored["same_file_refused"] = [w for w in stored["same_file_refused"] if w != args.reviewer]
    _write_json(work / "review" / "verdicts.json", stored)
    _count(work, "verdicts")
    print(f"Stored {len(rows)} verdicts for reviewer {args.reviewer} ({args.model})."
          + (f" {unchecked} say supported without evidence from the text: not checked." if unchecked else ""))
    return 1 if unchecked else 0


def _readings(work: Path) -> dict:
    data = _read_json(work / "review" / "readings.json", {"history": []})
    if not isinstance(data, dict) or not isinstance(data.get("history"), list):
        raise BadInput("review/readings.json is not a reading history")
    return data


def cmd_reading(args) -> int:
    work = Path(args.work)
    inv = _current(work)
    data = _read_json(Path(args.file))
    args.name, args.model, args.company = clean(args.name), clean(args.model), clean(args.company)
    if not args.model or not args.company or not args.name:
        raise BadInput("--name, --model and --company need who ran the reading, the model and its maker")
    stored = _readings(work)
    files = stored.setdefault("files", {})
    sha = pi.sha256_file(args.file) if Path(args.file).is_file() else ""
    other = "B" if args.reviewer == "A" else "A"
    if sha and files.get(other) == sha:
        raise BadInput(ONE_REVIEWER + " (this is the reading file the other reviewer gave; each reviewer writes "
                       f'its own read_{args.reviewer}.json with "reviewer": "{args.reviewer}" in it)')
    if isinstance(data, dict) and data.get("reviewer") not in (None, args.reviewer):
        raise BadInput(f"this reading says it is reviewer {clean(data['reviewer'])}'s, not {args.reviewer}'s")
    rows = data.get("paragraphs") if isinstance(data, dict) else None
    answers = data.get("held") if isinstance(data, dict) else None

    def mention(w):
        if isinstance(w, str):
            return {"words": w, "answer": ""}
        if isinstance(w, dict) and isinstance(w.get("words"), str) and w.get("answer") in (NO_NEW, SUPPORTED_BY):
            return w
        return None

    if not isinstance(rows, list) or not isinstance(answers, list) \
            or not all(isinstance(r, dict) and isinstance(r.get("paragraph"), int)
                       and isinstance(r.get("sources"), list) and all(mention(w) for w in r["sources"])
                       for r in rows):
        raise BadInput('a reading needs {"paragraphs": [{"paragraph", "sources"}], "held": [{"id", "answer"}]}; '
                       f'a source is exact words, or words with answer "{NO_NEW}" or "{SUPPORTED_BY}"')
    paragraphs = {p["paragraph"]: p for p in inv["paragraphs"]}
    read, done = _answered(stored["history"], args.reviewer)
    due = {n for n, p in paragraphs.items() if _para_key(p) not in read}
    given = [r["paragraph"] for r in rows]
    if len(set(given)) != len(given) or not set(given) <= set(paragraphs) or not due <= set(given):
        raise BadInput(f"every one of the {len(due)} paragraphs in reading_{args.reviewer}.json must be answered "
                       "exactly once; nothing stored")
    held = {h["id"]: h for h in inv["held"]}
    ids = [a.get("id") if isinstance(a, dict) else None for a in answers]
    if not all(isinstance(i, str) for i in ids) or len(set(ids)) != len(ids) or not set(ids) <= held.keys() \
            or not held.keys() - set(done) <= set(ids) \
            or not all(a.get("answer") in ("source", "not_a_source", NO_NEW, SUPPORTED_BY) for a in answers):
        raise BadInput(f'every one of the {len(held.keys() - set(done))} held items must be answered once, "source", '
                       f'"not_a_source", "{NO_NEW}" or "{SUPPORTED_BY}"; nothing stored')
    listed = []
    targets = None

    def record(p, words, answer, hid=""):
        nonlocal targets
        row = {"paragraph": squash(p["text"]), "number": p["paragraph"], "words": words, "answer": answer["answer"]}
        if answer["answer"] == SUPPORTED_BY:
            if (hid and "quote_id" in held[hid]) or len(_spans(p["text"], words)) != 1:
                raise BadInput("supported_by needs one visible occurrence of a name, not an uncited quotation; "
                               "give enough words to locate it once; nothing stored")
            if targets is None:
                targets = _attribution_targets(inv, _claims(work, inv, args.reports)[0])
            if not _valid_link(answer, targets.get(p["paragraph"], {})):
                raise BadInput(f'paragraph {p["paragraph"]}: supported_by needs a current citation_id, reference_id '
                               f'and claim_key from this paragraph and {MIN_EVIDENCE_WORDS} or more exact evidence '
                               "words from that entry's passage or context; nothing stored")
            row.update({k: answer[k] for k in (*LINK_FIELDS, "evidence")})
            if hid:
                row["held_id"] = hid
        listed.append(row)

    for r in rows:
        p = paragraphs[r["paragraph"]]
        for source in map(mention, r["sources"]):
            words = source["words"]
            if not squash(words) or not any(_spans(t, words) for t in (p["text"], p.get("raw", ""), *p.get("also", []))):
                raise BadInput(f"paragraph {r['paragraph']} does not hold the words \"{clean(words)}\"; nothing stored")
            record(p, words, source)
    for answer in answers:
        if answer["answer"] == SUPPORTED_BY:
            item = held[answer["id"]]
            record(paragraphs[item["paragraph"]], item["text"], answer, item["id"])
    stored["history"].append({
        "reviewer": args.reviewer, "name": args.name, "model": args.model, "company": args.company,
        "time": _now(), "read": [_para_key(paragraphs[n]) for n in given], "listed": listed,
        "held": {a["id"]: a["answer"] for a in answers}})
    files[args.reviewer] = sha
    _write_json(work / "review" / "readings.json", stored)
    _count(work, "reading")
    said = sum(a["answer"] in ("source", SUPPORTED_BY) for a in answers)
    print(f"Stored reviewer {args.reviewer}'s reading: {len(listed)} places listed, {said} held items called a source.")
    return 0


def _spans(text: str, words: str) -> list:
    """Where the listed words stand in a paragraph, ignoring case, spacing and punctuation."""
    want = squash(words).split()
    have = [(m.start(), m.end(), squash(m[0])) for m in re.finditer(r"[^\W_]+", text)]
    return [(have[i][0], have[i + len(want) - 1][1]) for i in range(len(have) - len(want) + 1)
            if want and [h[2] for h in have[i:i + len(want)]] == want]


def _valid_link(row: dict, options: dict) -> bool:
    if not all(isinstance(row.get(k), str) and row[k] for k in (*LINK_FIELDS, "evidence")):
        return False
    target = options.get(tuple(row[k] for k in LINK_FIELDS))
    return bool(target and _evidence_in(row["evidence"], target))


def _listed_paragraph(row: dict, numbered: dict, by_text: dict):
    """Older readings stored only text. New ones distinguish repeated paragraphs."""
    p = numbered.get(row.get("number"))
    return p if p and squash(p["text"]) == row["paragraph"] else by_text.get(row["paragraph"])


def _revisit_attributions(inv: dict, history: list, targets: dict, paragraphs: dict, by_text: dict) -> set:
    """Schedule earlier plain readings that still need a link. Never grant approval here."""
    # Give ordinary entry matching the benefit of every available mark. If that
    # would suffice, let the normal citation checks decide without another reading.
    available = {cid: "cleared" for options in targets.values() for cid, _, _ in options}
    needed = set()
    for h in history:
        for row in h["listed"]:
            if row.get("held_id") or row.get("answer") == NO_NEW:
                continue
            p = _listed_paragraph(row, paragraphs, by_text)
            if not p or p["paragraph"] not in targets or len(_spans(p["text"], row["words"])) != 1:
                continue
            if row.get("answer") == SUPPORTED_BY or not _covered(inv, p, row["words"], available, plain=True):
                needed.add((p["paragraph"], squash(row["words"]), ""))
    called = {hid for h in history for hid, answer in h["held"].items() if answer == "source"}
    for item in inv["held"]:
        n, words, hid = item["paragraph"], item["text"], item["id"]
        if n not in targets or "quote_id" in item or len(_spans(paragraphs[n]["text"], words)) != 1:
            continue
        if (n, squash(words), "") in needed or (hid in called and not (
                _names_author(words, inv["references"]) and _covered(inv, paragraphs[n], words, available))):
            needed.add((n, squash(words), hid))
    return needed


def _attribution_agreement(inv: dict, history: list, targets: dict, citations: dict | None = None):
    """Keep every flagged place open until both current readings agree on one checked source.

    A fresh claim or file invalidates the old links. An omitted place stays open.
    Held and freely listed answers each need both readers, and cannot disagree.
    """
    paragraphs = {p["paragraph"]: p for p in inv["paragraphs"]}
    by_text = {squash(p["text"]): p for p in inv["paragraphs"]}
    last_read = {(h["reviewer"], k): h for h in history for k in h["read"]}
    last_held = {(h["reviewer"], k): h for h in history for k in h["held"]}
    signed, choices = {}, {}
    if citations is None:
        signed = {place: {} for place in _revisit_attributions(inv, history, targets, paragraphs, by_text)}
    for h in history:
        who = h["reviewer"]
        for row in h["listed"]:
            if row.get("answer") != SUPPORTED_BY:
                continue
            p = _listed_paragraph(row, paragraphs, by_text)
            if not p:
                continue
            n, words, hid = p["paragraph"], squash(row["words"]), row.get("held_id", "")
            at = (n, words, hid)
            signers = signed.setdefault(at, {})
            latest = last_held.get((who, hid)) if hid else last_read.get((who, _para_key(p)))
            if latest is not h or len(_spans(p["text"], words)) != 1 or not _valid_link(row, targets.get(n, {})):
                continue
            choices.setdefault((n, words), set()).add(tuple(row[k] for k in LINK_FIELDS))
            if citations is None or citations.get(row["citation_id"]) == "cleared":
                signers[who] = h["name"].strip().casefold()
    approved, pending = set(), {"A": set(), "B": set()}
    for at, names in signed.items():
        n, words, hid = at
        if len(choices.get((n, words), ())) == 1 and set(names) == {"A", "B"} and names["A"] != names["B"]:
            approved.add(at)
        else:
            for who in "AB":
                if who not in names or len(names) == 2:
                    pending[who].add(at)
    return approved, pending


def _covered(inv: dict, paragraph: dict, words: str, citations: dict, plain: bool = False) -> bool:
    """Is what a reviewer listed a checked citation itself, or part of its entry?

    Every listed word must be in the matched entry, apart from plain linking
    words. Standing beside a good citation covers no name, figure, title or
    quotation from outside that entry. With *plain*, it does cover a phrase that
    holds none, such as "they argue": both reviewers judged that sentence.
    """
    refs = {r["id"]: r for r in inv["references"]}

    def allowed(marks):
        """The cited entries' words, and each mark's own words that its entry also holds."""
        out = set()
        for cite in marks:
            for rid in cite["reference_ids"]:
                written = set(squash(refs[rid]["raw"]).split())
                out |= paper_held.entry_words(refs[rid]) | written & set(squash(cite["text"]).split())
            out |= {w for w in squash(cite["text"]).split() if w.isdigit() and len(w) < 4}       # pages
        return out

    if paragraph["kind"] == "reference_entry":
        return not paper_held.leftover(words, paper_held.entry_words(refs[paragraph["reference_id"]]))
    places = _near(inv, paragraph, words, citations)
    if not places:                     # listed from the raw text or a hidden part
        mine = _cleared_in(inv, paragraph, citations)
        return bool(mine) and not paper_held.leftover(words, allowed(mine))
    for (shown, near), span in zip(places, _spans(paragraph["text"], words)):
        left = paper_held.leftover(shown, allowed(near))
        if near and _names_author(shown, [refs[r] for c in near for r in c["reference_ids"]]):
            left = paper_held.beyond_reporting(shown, left)       # "Robson found" beside Robson's own citation
        if near and left and plain:
            left = _names_outside(inv, paragraph, span, near, allowed(near))
        if not near or left:
            return False
    return True


def _names_outside(inv: dict, paragraph: dict, span: tuple, near: list, allowed: set) -> list:
    """What the listed words at *span* name that the entries of these citations do not hold."""
    text, (start, end) = paragraph["text"], span
    quoted = pi.quote_spans(text)[0]
    first = next((m.start() for a, b in pi.sentences(text, quoted) if a <= start < b
                  for m in [re.compile(r"[^\W_]").search(text, a)] if m), 0)
    ordinary = {w for p in inv["paragraphs"] if p["kind"] != "reference_entry"
                for w in re.findall(r"[^\W\d_]+", p["text"]) if w.islower()}
    # A quotation tied to these citations is checked word for word elsewhere; a title is not.
    ids = {c["id"] for c in near}
    checked = {(q["start"], q["end"]) for q in inv["quotes"] if q["paragraph"] == paragraph["paragraph"]
               and not q["title"] and q["citation_ids"] and set(q["citation_ids"]) <= ids}
    out = []
    for a, b, inside in quoted:
        if a < end and start < b:
            if (a, b) in checked:
                text = text[:a] + " " * (b - a) + text[b:]
            elif paper_held.leftover(inside, allowed):
                out.append(inside)
    return out + paper_held.names_outside(text, start, end, first, allowed, ordinary)


def _names_author(words: str, refs: list) -> bool:
    flat = f" {squash(words)} "
    return any(f" {squash(pi._surname(a))} " in flat for r in refs for a in r["authors"])


def _cleared_in(inv: dict, paragraph: dict, citations: dict) -> list:
    return [c for c in inv["citations"] if citations.get(c["id"]) == "cleared" and (
        c["paragraph"] == paragraph["paragraph"]
        or paragraph["kind"] == "footnote" and c.get("footnote") == paragraph.get("footnote"))]


def _near(inv: dict, paragraph: dict, words: str, citations: dict) -> list:
    """(the words as they stand, the cleared citations in the same sentence) for every place they stand in."""
    text, mine = paragraph["text"], _cleared_in(inv, paragraph, citations)
    spans = pi.sentences(text, pi.quote_spans(text)[0])
    out = []
    for start, end in _spans(text, words):
        a, b = next(((a, b) for a, b in spans if a <= start < b), (0, len(text)))
        out.append((" ".join(text[start:end].split()),
                    [c for c in mine if paragraph["kind"] == "footnote" or a <= c["start"] < b]))
    return out


def _reading_problems(work: Path, inv: dict, citations: dict, items: list | None = None):
    """(problems, held items both reviewers cleared, authors named again with no new claim)."""
    history = _readings(work)["history"]
    out, cleared, again = [], [], []
    paragraphs = {squash(p["text"]): p for p in inv["paragraphs"]}
    held = _held(inv, _marks(work))
    answers, names, complete = {}, {}, {}
    for who in "AB":
        mine = [h for h in history if h["reviewer"] == who]
        read, answers[who] = _answered(history, who)
        by = {k: h["name"].casefold() for h in mine for k in h["read"]}
        names[who] = {by[k] for k in map(_para_key, inv["paragraphs"]) if k in by}
        complete[who] = bool(mine) and {_para_key(p) for p in inv["paragraphs"]} <= read \
            and {h["id"] for h in held} <= set(answers[who])
        if not complete[who]:
            out.append(_problem("not_read", 0, f"reviewer {who} has not read this version of the paper",
                                f"have the reviewer answer review/reading_{who}.json in read_{who}.json, "
                                "then paper reading"))
    if names["A"] & names["B"]:
        out.append(_problem("one_reviewer", 0, ONE_REVIEWER,
                            "have a different reviewer do one reading, under that reviewer's --name"))

    cleared_refs = {r for c in inv["citations"] if citations.get(c["id"]) == "cleared" for r in c["reference_ids"]}

    numbered = {p["paragraph"]: p for p in inv["paragraphs"]}
    entries = {r["id"]: r for r in inv["references"]}
    targets = _attribution_targets(inv, _claims(work, inv)[0] if items is None else items)
    linked, _ = _attribution_agreement(inv, history, targets, citations)
    link_fix = ("have both reviewers identify one occurrence and the same cited entry in this paragraph "
                "with supported_by and supporting words, or reword or cut")

    def fix_for(paragraph: int, words: str, fix: str) -> str:
        ids = [m["id"] for m in inv["mentions"] if m["paragraph"] == paragraph and any(entries[r]["cited"] for r in
               m["reference_ids"]) and f" {squash(m['text'])} " in f" {squash(words)} "]
        return f"{fix}, or give passages for {', '.join(ids)} in passages.json" if ids else fix

    def authors_in(words: str, paragraph: dict) -> list:
        """Cited-and-cleared entries that these words name, when they name nothing else."""
        flat = f" {squash(words)} "
        hits = [r for r in inv["references"] if r["id"] in cleared_refs
                and any(f" {squash(pi._surname(a))} " in flat for a in r["authors"])]
        if not hits:
            return []
        allowed = set().union(*(paper_held.entry_words(r) for r in hits))
        left = paper_held.leftover(words, allowed)
        places = _near(inv, paragraph, words, citations)
        if places and all(near for _, near in places):     # inside another cited source's account
            left = paper_held.beyond_reporting(words, left)
        return [] if left else [r["id"] for r in hits]

    for item in held:
        said = [h for h in history if h["held"].get(item["id"]) in ("source", SUPPORTED_BY)]
        both = [answers[w].get(item["id"]) if complete[w] else None for w in "AB"]
        named = (item["paragraph"], squash(item["text"]), "") in linked
        kind = "quote_no_citation" if "quote_id" in item else "held_is_a_source" if said or named else "held"
        if named or any(h["held"].get(item["id"]) == SUPPORTED_BY for h in said):
            if "quote_id" not in item and both == [SUPPORTED_BY] * 2 \
                    and (item["paragraph"], squash(item["text"]), item["id"]) in linked:
                continue
            out.append(_problem(kind, item["line"], f"\"{item['text']}\" has no agreed, checked attribution", link_fix))
            continue
        if not said and both == ["not_a_source"] * 2:
            cleared.append(item)
            continue
        if not said and both == [NO_NEW] * 2 and "quote_id" not in item \
                and authors_in(item["text"], numbered[item["paragraph"]]):
            again.append({"line": item["line"], "words": item["text"]})
            continue
        # Called a source, and it is one that was checked in this very sentence.
        if said and None not in both and "quote_id" not in item and _names_author(item["text"], inv["references"]) \
                and _covered(inv, numbered[item["paragraph"]], item["text"], citations):
            continue
        if said:
            what = f"reviewer {said[0]['reviewer']} says \"{item['text']}\" {NOT_A_SOURCE_NAMED}"
        elif NO_NEW in both:
            what = (f"\"{item['text']}\" is taken as naming an author again only when both reviewers say so and "
                    "that author has a cleared citation")
        else:
            what = f"held until both reviewers answer it: \"{item['text']}\" ({item['why']})"
        out.append(_problem(kind, item["line"], what, fix_for(
            item["paragraph"], item["text"], "cite it in a standard style, quote exactly, reword, or cut")))
    seen = set()
    agreed: dict = {}                  # (paragraph, entry) -> reviewers who saw no new claim
    for reading in history:
        for row in reading["listed"]:
            if row.get("held_id"):
                continue
            paragraph = _listed_paragraph(row, numbered, paragraphs)
            if paragraph is None:
                continue
            answer = row.get("answer", "")
            key = (paragraph["paragraph"], squash(row["words"]), answer)
            if answer != NO_NEW and (*key[:2], "") in linked:
                continue
            ids = authors_in(row["words"], paragraph) if answer == NO_NEW else []
            for rid in ids:
                agreed.setdefault((row["paragraph"], rid), {})[reading["reviewer"]] = row["words"]
            if key in seen or ids:
                continue
            seen.add(key)
            if answer == SUPPORTED_BY:
                out.append(_problem("mention_not_cited", paragraph["line"],
                                    f"\"{clean(row['words'])}\" has no agreed, checked attribution", link_fix))
                continue
            if answer == NO_NEW or not _covered(inv, paragraph, row["words"], citations, plain=True):
                out.append(_problem("mention_not_cited", paragraph["line"],
                                    f"reviewer {reading['reviewer']}: \"{clean(row['words'])}\" {NOT_A_SOURCE_NAMED}",
                                    fix_for(paragraph["paragraph"], row["words"],
                                            "cite it in a standard style, reword, or cut")))
    for (text, rid), who in agreed.items():
        line, words = paragraphs[text]["line"], clean(next(iter(who.values())))
        if set(who) >= {"A", "B"}:
            again.append({"line": line, "words": words})
        else:
            out.append(_problem("mention_not_cited", line,
                                f"only reviewer {', '.join(who)} says \"{words}\" adds no new claim; "
                                "both reviewers must agree", "cite it in a standard style, reword, or cut"))
    return out, cleared, list({(a["line"], a["words"]): a for a in again}.values())


def _sentence_key(claim: str) -> str:
    """The sentence with punctuation, case, spacing, invisible characters and page numbers removed."""
    claim = claim.replace(">>>", " thismark ")          # which mark is pointed out matters
    claim = re.sub(r"\b(?:pp?|para|paras|ch|chap|sec)\b\.?\s*\d+(?:\s*[-\u2013]\s*\d+)?", " ", claim)
    return squash(claim).replace(" ", "")


def _same_passage(one: str, other: str) -> bool:
    """Trimming or extending a passage does not make a new one."""
    a, b = squash(one).split(), squash(other).split()
    run = difflib.SequenceMatcher(None, a, b, autojunk=False).find_longest_match(0, len(a), 0, len(b)).size
    shorter = min(len(a), len(b))
    return run >= min(5, max(1, (shorter + 1) // 2))


def _covers(passages: list, refused: list) -> bool:
    return all(any(_same_passage(p, r) for r in refused) for p in passages)


def _paper_key(text: str) -> str:
    return hashlib.sha256(_sentence_key(text).encode()).hexdigest()


def _standing_refusals(item: dict, history: list) -> list:
    """The "no" answers that still hold for this claim and these passages.

    An edit elsewhere in the paper changes nothing: the claim's own paragraph has
    to change. With the same paragraph one new passage may be tried; after a
    second "no" the paragraph itself has to change. A quotation judged misleading
    stays so until its paragraph or the quotation changes.
    """
    want = _sentence_key(item["claim"])
    quotation = squash(item.get("quotation", ""))
    wanted = {want, _sentence_key(item["at"])} if item.get("at") else {want}     # older records hold a sentence
    said = [h for h in history if h["verdict"] == "not_supported" and h.get("kind", "") == item.get("kind", "")
            and _sentence_key(h["claim"]) in wanted
            and squash(h.get("quotation", "")) == quotation]
    if quotation:
        return said
    passages = [p["passage"] for p in item["passages"]]
    same = [h for h in said if _covers(passages, h["passages"])]
    if same:
        return same
    tried: list = []
    for h in said:
        if not any(_covers(h["passages"], other) for other in tried):
            tried.append(h["passages"])
    return said if len(tried) >= 2 else []


def _review_problems(items: list, history: list):
    """(problems, citations both reviewers cleared). A recorded "no" stands."""
    problems, cleared = [], set()
    for item in items:
        ok = True
        quoted = item.get("kind") == "quotation"
        identity = item.get("kind") in ("work", "book")
        claim = f"the quotation \"{item['quotation']}\"" if quoted \
            else f"the paragraph at \"{item.get('at') or item['claim']}\""
        if identity:
            claim = f"the file for \"{item['claim']}\""
        if item.get("kind") == "book":
            claim = f"the names \"{item['names']['entry']}\" and \"{item['names']['record']}\""
        mine = [h for h in history if h["item"] == item["key"]]
        standing = _standing_refusals(item, history)
        for who in "AB":
            answers = [h for h in mine if h["reviewer"] == who]
            refusals = [h for h in standing if h["reviewer"] == who]
            if refusals:
                ok = False
                no = refusals[0]
                later = " A later yes does not undo it." \
                    if not answers or answers[-1]["verdict"] != "not_supported" else ""
                problems.append(_problem("reviewer_says_no", item["line"],
                                         (f"reviewer {who} ({no['model']}) says {claim} are not the same: "
                                          if item.get("kind") == "book" else
                                          f"reviewer {who} ({no['model']}) says {claim} is not the work the entry "
                                          "names: " if identity else
                                          f"reviewer {who} ({no['model']}) judges {claim} misleading: " if quoted else
                                          f"reviewer {who} ({no['model']}) says the source does not support {claim}: ")
                                         +
                                         f"{no['problem'] or 'no reason given'}.{later}",
                                         "quote exactly, reword to what the source says, or cut",
                                         item["citation_ids"]))
            elif not answers:
                ok = False
                problems.append(_problem("not_reviewed", item["line"], f"reviewer {who} has not judged {claim}",
                                         "run paper packets, have the reviewer answer, then paper verdicts",
                                         item["citation_ids"]))
            elif answers[-1]["verdict"] not in (("supported", "silent") if identity else ("supported",)) \
                    or not identity and not _evidence_in(answers[-1]["evidence"], item):
                ok = False
                problems.append(_problem("evidence_not_in_text", item["line"],
                                         f"reviewer {who} gave evidence words that are not in the text for {claim}",
                                         "have the reviewer copy the words exactly", item["citation_ids"]))
        if ok and not identity:            # knowing the work says nothing about a sentence citing it
            cleared.update(item["citation_ids"])
    return problems, cleared


def _earlier_refusals(items: list, cleared: set, history: list) -> list:
    """Items that pass now although a reviewer refused an earlier wording or passage."""
    out = []
    for item in items:
        if item.get("kind") in ("work", "book") or not set(item["citation_ids"]) <= cleared:
            continue
        passages = {p["passage"] for p in item["passages"]}
        refusals = [h for h in history if h["verdict"] == "not_supported" and h["item"] != item["key"]
                    and bool(h.get("quotation")) == (item.get("kind") == "quotation") and (
            h["claim"] == item["claim"] or passages == set(h["passages"])
            or (set(h.get("reference_ids", [])) & set(item["reference_ids"])
                and difflib.SequenceMatcher(None, h["claim"], item["claim"]).ratio() >= 0.5))]
        if refusals:
            out.append({"line": item["line"], "claim": item["claim"],
                        "refusals": [{"reviewer": h["reviewer"], "model": h["model"], "claim": h["claim"],
                                      "reason": h["problem"] or "no reason given"} for h in refusals]})
    return out


def _one_reviewer_problems(items: list, stored: dict) -> list:
    """Both sides of a review under one name, or one answer file offered for both."""
    fix = "have a different reviewer answer its own packet, then paper verdicts with that reviewer's --name"
    out = []
    for item in items:
        latest = {h["reviewer"]: h["name"].strip().casefold()
                  for h in stored["history"] if h["item"] == item["key"]}
        if len(latest) == 2 and latest["A"] == latest["B"]:
            out.append(_problem("one_reviewer", item["line"], ONE_REVIEWER, fix, item["citation_ids"]))
    files = stored["files"]
    if not out and (stored["same_file_refused"] or (files.get("A") and files.get("A") == files.get("B"))):
        out.append(_problem("one_reviewer", 0, ONE_REVIEWER, fix))
    return out


def _one_company(items: list, history: list) -> bool:
    """Was any item judged by two reviewers whose models one company makes?"""
    for item in items:
        latest = {h["reviewer"]: h.get("company", "").strip().casefold()
                  for h in history if h["item"] == item["key"]}
        if len(latest) == 2 and latest["A"] == latest["B"]:
            return True
    return False


def _step_problems(work: Path, inv: dict) -> list[dict]:
    saved = _read_json(work / "inventory.json")
    out = []

    def stale(step, why):
        out.append(_problem("stale", 0, f"the {step} step is out of date: {why}", f"run paper {step} again"))

    if saved["paper_sha256"] != inv["paper_sha256"]:
        stale("inventory", "the paper changed")
    for step in ("references", "quotes", "claims"):
        data = _read_json(work / "steps" / f"{step}.json")
        if data is None:
            out.append(_problem("step_not_run", 0, f"the {step} step has not been run", f"run paper {step}"))
        elif data["paper_sha256"] != inv["paper_sha256"]:
            stale(step, "the paper changed")
        elif step == "references" and any(r.get("status") == "found" and "venue_unread" not in r
                                          for r in data.get("results", {}).values()):
            stale(step, "it was saved without the venue check")
        elif step != "references" and data.get("sources") != _source_shas(work):
            stale(step, "the sources changed")
        elif step == "claims" and data.get("passages_sha256") != _passages_sha(work):
            stale(step, "passages.json changed")
    return out


def build_report(work: Path, reports=None) -> dict:
    inv = _inventory(work)
    refs = {r["id"]: r for r in inv["references"]}
    loaded, broken, loose = _sources(work, inv, reports)
    marks = _marks(work)

    problems = _step_problems(work, inv)
    for p in inv["problems"]:
        ids = [p["citation_id"]] if "citation_id" in p else []
        problems.append(_problem(p["kind"], p["line"], p["what"], p["fix"], ids))
    checked = _read_json(work / "steps" / "references.json", {}) or {}
    results = checked.get("results", {})
    asked = _work_items(inv, loaded, results)
    works = [i for i in asked if i["kind"] == "work"]
    history = _verdicts(work)["history"]
    # A file that is silent about the entry's book or proceedings cannot prove the entry.
    same_book = {i["reference_ids"][0] for i in asked if i["kind"] == "book" and not _review_problems([i], history)[0]}
    silent = {i["reference_ids"][0] for i in works
              if any(h["item"] == i["key"] and h["verdict"] == "silent" for h in history)}
    left_to_file = _file_may_prove(inv, results, loaded) - silent
    problems += _reference_problems(inv, results, left_to_file | same_book)
    # Neither the preprint record nor the file confirms what the entry prints as its venue.
    unconfirmed = {rid for rid in silent if (results.get(rid) or {}).get("venue_unread")}
    for rid in sorted(unconfirmed):
        problems.append(_problem("reference_not_checked", refs[rid]["line"],
                                 f"reference {_label(refs[rid])} could not be checked (its preprint record names no "
                                 f"venue, and a reviewer says the file is silent about it): {refs[rid]['raw']}",
                                 "cite the preprint without a venue, or supply a copy that names it",
                                 _citing(inv, rid)))
    for name in loose:
        problems.append(_problem("source_no_record", 0, f"sources/{name} has no record of where it came from",
                                 "add it with paper sources --add, or remove it"))
    for rid, ref in refs.items():
        if not ref["cited"] or rid in loaded:
            continue
        refused = _rejected(work).get(rid)
        missing = f"the download from {refused['url']} was {refused['why']}" if refused \
            else "no digital text has been recorded"
        kind, what = broken.get(rid, ("no_source_text", missing))
        first = next(c for c in inv["citations"] if rid in c["reference_ids"])
        problems.append(_problem(kind, first["line"], f"{_label(ref)}: {what}",
                                 f"add the text with paper sources --add {rid} FILE --from \"...\", or cut the citation",
                                 _citing(inv, rid)))
    quote_records, quote_problems = _check_quotes(inv, loaded, marks)
    problems += quote_problems
    items, claim_problems, warnings = _claim_items(inv, loaded, quote_records, _passage_rows(work))
    problems += claim_problems
    stored = _verdicts(work)
    history = stored["history"]
    identity_problems, _ = _review_problems(asked, history)
    review_problems, by_review = _review_problems(items, history)
    problems += identity_problems + review_problems + _one_reviewer_problems(asked + items, stored)

    proved = {i["reference_ids"][0] for i in works
              if i["reference_ids"][0] in left_to_file and not _review_problems([i], history)[0]}

    reviewed = {c for i in items for c in i["citation_ids"]}
    citations = []
    for cite in inv["citations"]:
        mine = [p for p in problems if cite["id"] in p["citation_ids"]]
        entry = {"id": cite["id"], "line": cite["line"], "text": cite["text"], "sentence": cite["sentence"],
                 "reference_ids": cite["reference_ids"], "cleared_by": None}
        if mine:
            entry["status"] = "not checked" if all(p["kind"] in NOT_CHECKED for p in mine) else "failed"
        elif cite["id"] in by_review and cite["id"] in reviewed:
            entry.update(status="cleared", cleared_by="two AI reviewers")
        else:
            entry["status"] = "not checked"
            problems.append(_problem("not_reviewed", cite["line"],
                                     f"citation {cite['text']} could not be put to review with its sentence",
                                     "clear the other problems in that sentence", [cite["id"]]))
        entry["problems"] = [p["kind"] for p in mine]
        citations.append(entry)

    for item in items:
        if item.get("kind") != "quotation":
            continue
        verdicts = {h["reviewer"]: h["verdict"] for h in history if h["item"] == item["key"]}
        for record in quote_records.values():
            if record["text"] == item["quotation"] and record["line"] == item["line"]:
                record["fair"] = "misleading" if _standing_refusals(item, history) else \
                    "fair" if [verdicts.get(w) for w in "AB"] == ["supported"] * 2 else "not yet judged"
    reading_problems, held_cleared, named_again = _reading_problems(
        work, inv, {c["id"]: c["status"] for c in citations}, items)
    problems += reading_problems
    if inv["not_shown"]:
        problems.append(_problem("not_shown", 0, "words in the file that were not shown to reviewers: "
                                 + " ".join(inv["not_shown"][:40]), "move them into ordinary text, or cut them"))
    warnings_unread = [f"the source for {_label(refs[r])}: {source.unread}"
                       for r, source in loaded.items() if source.unread and r in refs]

    warnings = [w["what"] for w in inv["warnings"]] + warnings + warnings_unread
    used_marks = [{"id": q["id"], "line": q["line"], "text": q["text"], "reason": marks[q["id"]]}
                  for q in inv["quotes"] if q["id"] in marks and not q["citation_ids"]]
    # The reviewers of record are the latest to answer on each side.
    models = {h["reviewer"]: {"name": h["name"], "model": h["model"], "company": h.get("company", "")}
              for h in history}
    passed = not problems and all(c["status"] == "cleared" for c in citations)
    return {"result": "PASS" if passed else "FAIL", "paper": Path(inv["paper"]).name,
            "paper_sha256": inv["paper_sha256"], "place": inv["place"],
            "citations": citations, "problems": sorted(problems, key=lambda p: (p["line"], p["kind"])),
            "quotes": list(quote_records.values()), "marked_not_source_quotation": used_marks,
            "references": [{"id": r["id"], "line": r["line"], "entry": r["raw"], "cited": r["cited"],
                            "status": SAME_BOOK if r["id"] in same_book
                            else LINK_PROOF if r["id"] in proved and results[r["id"]].get("no_author")
                            else FILE_PROOF if r["id"] in proved
                            else "not_checked" if r["id"] in unconfirmed
                            else results.get(r["id"], {}).get("status", "not_checked"),
                            "title": _as_named(r, results.get(r["id"], {}))["title"], "lookup": results.get(r["id"], {}),
                            "source": _manifest(work).get(r["id"])} for r in inv["references"]],
            "held_cleared": held_cleared, "named_again": named_again, "not_shown_to_reviewers": inv["not_shown"],
            "reviewers": models,
            "same_model": len(models) == 2 and models["A"]["model"].casefold() == models["B"]["model"].casefold(),
            "warnings": warnings, "note": FIXED_LINE, "not_citations": inv["not_citations"],
            "review_history": history, "steps": _step_summary(work),
            "named_without_citation": inv["named_without_citation"],
            "one_company": _one_company(asked + items, history),
            "passed_after_refusal": _earlier_refusals(items, {c["id"] for c in citations
                                                             if c["status"] == "cleared"}, history)}


def _said(h: dict) -> str:
    """A stored verdict in the words the reviewer used."""
    if h.get("kind") == "work" and h["verdict"] in ("supported", "not_supported"):
        return "yes, the file is this work" if h["verdict"] == "supported" else "no, the file is not this work"
    if h.get("quotation"):
        return "fair" if h["verdict"] == "supported" else \
            "misleading" if h["verdict"] == "not_supported" else h["verdict"].replace("_", " ")
    return h["verdict"].replace("_", " ")


def _markdown(report: dict) -> str:
    place = report["place"]
    cites = report["citations"]
    cleared = sum(c["status"] == "cleared" for c in cites)
    failed = sum(c["status"] == "failed" for c in cites)
    unchecked = len(cites) - cleared - failed
    counts = f"{len(cites)} citations: {cleared} cleared"
    if failed:
        counts += f", {failed} failed"
    if unchecked:
        counts += f", {unchecked} not checked"
    result = report["result"]
    if result == "PASS" and report["one_company"]:
        result += ", reviewers from one company"
    def one(text):
        return clean(text)

    lines = [f"# {result}: {one(report['paper'])}", ""]
    for proof in (FILE_PROOF, LINK_PROOF):
        own = [f"{one(r['title'])} (from {one(r['source']['from'])})" for r in report["references"]
               if r["status"] == proof]
        if own:
            lines += [f"{report['result']}, {len(own)} work{'s' * (len(own) != 1)} {proof}: " + "; ".join(own), ""]
    by_hand = [one(r["title"] or r["id"]) for r in report["references"]
               if r["source"] and r["source"]["how"] == "supplied by hand"]
    if by_hand:
        lines += [f"{report['result']}, {len(by_hand)} source{'s' * (len(by_hand) != 1)} added by hand: "
                  + "; ".join(by_hand), ""]
    lines += [counts,
             f"{len(report['quotes'])} quotations, {len(report['references'])} reference entries, "
             f"{len(report['problems'])} problems", "", report["note"], PAGE_NOTE, ""]
    again = report["passed_after_refusal"]
    if again:
        lines.append(f"{len(again)} item{'s' * (len(again) != 1)} passed after a reviewer first said no:")
        for item in again:
            for no in item["refusals"]:
                lines.append(f"- {report['place']} {item['line']}: reviewer {no['reviewer']} ({no['model']}) said no to "
                             f"\"{one(no['claim'])}\": {one(no['reason'])}")
        lines.append("")
    for who, r in sorted(report["reviewers"].items()):
        lines.append(f"Reviewer {who}: {one(r['name'])}, model {one(r['model'])}, "
                     f"company {one(r['company']) or 'not recorded'}")
    if report["same_model"]:
        lines.append("Both reviewers were the same model, so their agreement is weaker evidence.")
    if report["one_company"]:
        lines.append("Both reviewers' models come from one company. Reviewers from two different companies are safer.")
    steps = report["steps"]
    looked = steps.get("references")
    if looked:
        when = "this run" if looked["this_run"] else f"an earlier run, {looked['time']}"
        lines.append(f"Reference lookups are from {when}. Quotations and passages were checked again "
                     "for this report. Reviewer verdicts are the stored ones.")
    lines += [f"Paper sha256: {report['paper_sha256']}", "", "## Steps", ""]
    for name, step in steps.items():
        when = "this run" if step["this_run"] else f"an earlier run ({step['time']})"
        lines.append(f"- {name}: run {step['runs']} time{'s' * (step['runs'] != 1)}, last from {when}")
    lines.append("")

    if report["problems"]:
        lines += ["## What to fix", ""]
        for p in report["problems"]:
            where = f"{place} {p['line']}" if p["line"] else "whole paper"
            what, fix = one(p["what"]).rstrip("."), p["fix"].rstrip(".")
            lines.append(f"- {where}: {what}. Fix: {fix}.")
        lines.append("")
    noted = [r for r in report["references"] if r["lookup"]]
    lines += ["## Lookup notes", ""]
    for r in noted:
        found = r["lookup"].get("record") or {}
        record = ", ".join(one(found[k]) for k in ("title", "year", "venue", "source") if found.get(k))
        noted_text = "; ".join(filter(None, [r["lookup"].get("note") or r["lookup"].get("status"),
                                              *(r["lookup"].get("warnings") or [])]))
        lines.append(f"- {r['id']}: {one(noted_text)}"
                     + (f". Record: {record}" if record else ""))
    lines += [""]
    lines += ["## Every citation", ""]
    for c in cites:
        how = f"cleared by {c['cleared_by']}" if c["cleared_by"] else c["status"]
        lines.append(f"- {place} {c['line']}, {c['id']}, {one(c['text'])}: {how}"
                     + (" (page not checked)" if c["cleared_by"] else ""))
    lines += ["", "## Every quotation", ""]
    def fairness(q):
        if q.get("fair") == "fair":
            return FAIR if q["status"] == "exact" else f"{q['status']}, fair use (two AI reviewers)"
        return q["status"] + (f", use {q['fair']}" if q.get("fair") else "")

    lines += [f"- {place} {q['line']}, \"{one(q['text'])}\": {fairness(q)}"
              + (f". {one(q['note'])}" if q.get("note") else "") for q in report["quotes"]]
    lines += ["", "## Reference entries and source texts", ""]
    for r in report["references"]:
        source = r["source"]
        text = f"{source['how']}, from {one(source['from'])}, {source['time']}, {source.get('words', 0)} words" \
            if source else "no source text"
        lines.append(f"- {r['id']}, {r['status']}, {one(r['entry'])} [{text}]")
    if report["named_without_citation"]:
        lines += ["", "## Names a listed author without a citation (not checked)", ""]
        lines += [f"- {place} {n['line']}: {one(n['sentence'])} [{', '.join(n['ids'])}]"
                  for n in report["named_without_citation"]]
    if report["named_again"]:
        lines += ["", "## Authors named again with no new claim (both reviewers)", ""]
        lines += [f"- {place} {a['line']}: {one(a['words'])}" for a in report["named_again"]]
    if report["held_cleared"]:
        lines += ["", "## Held items both reviewers called not a source", ""]
        lines += [f"- {place} {h['line']}: {one(h['text'])}, {one(h['why'])}" for h in report["held_cleared"]]
    if report["review_history"]:
        lines += ["", "## Review history", ""]
        for claim in dict.fromkeys(h["claim"] for h in report["review_history"]):
            lines.append(f"- {one(claim)}")
            of_claim = [h for h in report["review_history"] if h["claim"] == claim]
            versions = list(dict.fromkeys(h["item"] for h in of_claim))
            for h in of_claim:
                version = f", passage set {versions.index(h['item']) + 1}" if len(versions) > 1 else ""
                reason = f": {one(h['problem'])}" if h["problem"] else ""
                lines.append(f"  - {h['time']}, reviewer {h['reviewer']}, {h['model']}{version}: "
                             f"{_said(h)}{reason}")
    if report["warnings"]:
        lines += ["", "## Warnings", ""] + [f"- {one(w)}" for w in report["warnings"]]
    return "\n".join(lines) + "\n"


def _screen(report: dict, text: str) -> str:
    """What fits on one screen: the result and what stands in the way."""
    head = text.split("\n## ")[0].split("\nReviewer ")[0].split("\nReference lookups")[0].split("\nPaper sha256")[0]
    out = [head.rstrip()]
    held = [p for p in report["problems"] if p["kind"] == "held"]
    rest = [p for p in report["problems"] if p["kind"] not in ("held", "step_not_run")]
    lines = []
    for p in rest:
        where = f"{report['place']} {p['line']}" if p["line"] else "whole paper"
        lines.append(f"- {where}: {clean(p['what'])}")
    if lines or held:
        waiting = all(p["kind"] in WAITING for p in rest + held)
        out += ["", "Waiting for reviewers:" if waiting else "What to fix:"] + lines[:12]
        if len(lines) > 12:
            out.append(f"- and {len(lines) - 12} more, listed in report.md")
        if held:
            out.append(f"- {len(held)} held item{'s' * (len(held) != 1)} waiting for both reviewers' readings")
    return "\n".join(out)


def cmd_report(args) -> int:
    work = Path(args.work)
    for name in ("report.md", "report.json"):          # never leave an old PASS behind a refusal
        (work / name).unlink(missing_ok=True)
    if not (work / "inventory.json").is_file():
        _inventory(work)                      # refuses before anything is written
    _count(work, "report")
    report = build_report(work, args.reports)
    _write_json(work / "report.json", report)
    text = _markdown(report)
    (work / "report.md").write_text(text, encoding="utf-8")
    print(_screen(report, text))
    print(f"\nFull report: {work / 'report.md'}")
    return 0 if report["result"] == "PASS" else 1


def _forget(work: Path, fetching: bool) -> None:
    """Drop every stored step result. Reviewer verdicts and the inputs stay."""
    for path in (work / "steps").glob("*.json"):
        path.unlink()
    (work / "review" / "key.json").unlink(missing_ok=True)
    data = _read_json(work / "sources.json")
    if not data:
        return
    data.pop("rejected", None)
    if fetching:                              # downloads are results too; files added by hand are inputs
        for rid, record in list(data["sources"].items()):
            if record["how"] == "downloaded":
                path = work / "sources" / Path(record["file"]).name
                if path.is_file():
                    (work / "replaced").mkdir(exist_ok=True)
                    path.replace(work / "replaced" / path.name)
                del data["sources"][rid]
    _write_json(work / "sources.json", data)


def cmd_check(args) -> int:
    work = Path(args.work)
    if args.fresh:
        _forget(work, args.fetch)
        if not args.fetch:
            print("Without --fetch, files already downloaded are kept and not downloaded again.")
    _count(work, "check")
    args.add = args.origin = None
    for step in (cmd_inventory, cmd_references, cmd_sources, cmd_quotes, cmd_claims, cmd_packets):
        if step is cmd_sources:                       # downloads and refusals are worth seeing
            step(args)
        else:
            with contextlib.redirect_stdout(io.StringIO()):
                step(args)
    code = cmd_report(args)
    report = _read_json(work / "report.json")
    kinds = {p["kind"] for p in report["problems"]}
    needed = []
    for ref in report["references"]:
        if ref["cited"] and not ref["source"]:
            needed.append(f"the text of {ref['id']}: paper sources --add {ref['id']} FILE "
                          f"--from \"where it came from\" --work {work}")
    if kinds & {"no_passage", "passage_not_found"}:
        cite = next((c for p in report["problems"] if p["kind"] in ("no_passage", "passage_not_found")
                     for c in report["citations"] if c["id"] in p["citation_ids"]), report["citations"][0])
        needed.append(f"exact supporting passages in {work / 'passages.json'} for the citations named above, "
                      "then run check again. The file is a list like this:\n  "
                      + SHAPE.format(c=cite["id"], r=(cite["reference_ids"] or ["R-..."])[0]))
    review = work / "review"
    waiting = {who: [] for who in "AB"}
    if kinds & {"not_read", "held", "held_is_a_source", "mention_not_cited"}:
        for who in "AB":
            packet = _read_json(review / f"reading_{who}.json")
            due, held = len(packet["paragraphs"]), len(packet["held"])
            if due or held:
                waiting[who].append(f"reads reading_{who}.json ({due} paragraphs, {held} held items) and writes "
                                    f"read_{who}.json, stored with paper reading")
    if kinds & {"not_reviewed", "evidence_not_in_text", "one_reviewer"}:
        history = _verdicts(work)["history"]
        items = (_read_json(review / "key.json", {}) or {}).get("items", {})
        for who in "AB":
            if not _pending(history, items, who):
                continue
            packets = sorted(p.name for p in review.glob(f"packet_{who}_*.json"))
            if packets:
                waiting[who].append(f"reads {', '.join(packets)} and the source_{who}_ files they name, "
                                    f"and writes answers_{who}.json, "
                                    "stored with paper verdicts")
    for who, jobs in waiting.items():
        if jobs:
            needed.append(f"reviewer {who}, given INSTRUCTIONS_{who}.md in {review}: " + "; ".join(jobs))
    if any(waiting.values()):
        needed.append(f"both stored with --reviewer A|B --name WHO --model NAME --company NAME --file F --work {work}")
    if kinds - NOT_CHECKED - {"no_passage", "passage_not_found", "one_reviewer"}:
        needed.append("fixes to the paper or its sources, one per line under What to fix")
    if needed:
        print("\nStill needed:")
        for line in needed:
            print(f"- {line}")
    return code


class _Pipe:
    """Printing into a pipe whose reader has gone must not stop the check."""

    def __init__(self, stream):
        self.stream = stream

    def _try(self, action, *args):
        try:
            action(*args)
        except BrokenPipeError:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, self.stream.fileno())
            os.close(devnull)

    def write(self, text):
        # Nothing read from a paper, a source or a reviewer may steer the terminal.
        safe = "".join(c for c in text if c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cf", "Zl", "Zp"))
        self._try(self.stream.write, safe)
        return len(text)

    def flush(self):
        self._try(self.stream.flush)


def main(argv=None, *, reports=None) -> int:
    parser = argparse.ArgumentParser(prog="run.py paper", description="The gate a paper must pass.")
    sub = parser.add_subparsers(dest="command", required=True)

    def command(name, func, help_text, paper=False):
        p = sub.add_parser(name, help=help_text, description=help_text)
        if paper:
            p.add_argument("--paper", required=True, help=".md, .txt, .html or .docx")
        p.add_argument("--work", required=True, help="folder for this paper's check")
        p.set_defaults(func=func)
        return p

    command("inventory", cmd_inventory, "list quotations, citations and reference entries", paper=True)
    command("references", cmd_references, "check that every reference entry exists")
    p = command("sources", cmd_sources, "collect the text of every cited reference")
    p.add_argument("--fetch", action="store_true", help="download from each reference's address")
    p.add_argument("--add", nargs=2, metavar=("REF", "FILE"), help="record a file supplied by hand")
    p.add_argument("--from", dest="origin", help="where the added file came from")
    command("quotes", cmd_quotes, "check each quotation against its cited source")
    command("claims", cmd_claims, "check the passages given in passages.json")
    command("packets", cmd_packets, "write the two blind reviewer packets")
    p = command("reading", cmd_reading, "store one reviewer's reading of the whole paper")
    p.add_argument("--reviewer", required=True, choices=("A", "B"))
    p.add_argument("--model", required=True)
    p.add_argument("--company", required=True, help="the company that makes the model")
    p.add_argument("--name", required=True, help="who ran the reading")
    p.add_argument("--file", required=True)
    p = command("verdicts", cmd_verdicts, "store one reviewer's answers")
    p.add_argument("--reviewer", required=True, choices=("A", "B"))
    p.add_argument("--model", required=True)
    p.add_argument("--company", required=True, help="the company that makes the model")
    p.add_argument("--name", required=True, help="who ran the review")
    p.add_argument("--file", required=True)
    command("report", cmd_report, "write report.json and report.md")
    p = command("check", cmd_check, "run every step that can run now", paper=True)
    p.add_argument("--fetch", action="store_true")
    p.add_argument("--fresh", action="store_true",
                   help="ignore stored step results (not reviewer verdicts) and redo lookups and checks")
    args = parser.parse_args(argv)
    args.reports = reports
    global _RUN
    _RUN = secrets.token_hex(6)
    stream = sys.stdout
    sys.stdout = _Pipe(stream)
    try:
        return args.func(args)
    except BadInput as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 2
    except (OSError, KeyError, TypeError, AttributeError, ValueError) as exc:
        # A damaged work folder or source is bad input, never a pass.
        print(f"FAIL: could not finish: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        sys.stdout.flush()
        sys.stdout = stream


if __name__ == "__main__":
    raise SystemExit(main())
