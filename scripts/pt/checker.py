"""check-citations: put build/check.md through the vendored Concordance gate.

Nothing is judged here. This hands Concordance the source files on disk and, as
supporting passages, the quotes of the notes that draft.md names at each
citation, then passes its verdict on. Its work folder, citations/, is the only
place written to. check.md says what paper.md says with numbered citations;
render proves that, and this refuses either file if draft.md has moved on.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

from . import draft as drafting
from . import render as rendering
from . import sources as sourcing

VENDOR = Path(__file__).resolve().parents[2] / "vendor" / "concordance"
RUNNER = None          # tests put a stand-in here that fakes the network
RETRY_WAITS = (5, 20)  # seconds before asking again when a lookup by identifier failed
TOO_SLOW = "took too long to read"
NUMBERS = r"\[\d+(?:\s*[,;\u2013-]\s*\d+)*\]"      # a citation mark in build/check.md
EXTRACTED = "text extracted from original.pdf by paper-trail"


class CannotRun(Exception):
    pass


class Stale(Exception):
    pass


def vendor_problem():
    """Why the vendored copy cannot be trusted, or None."""
    try:
        wanted = json.loads((VENDOR / "VERSION").read_text(encoding="utf-8"))["files"]
        present = {p.relative_to(VENDOR).as_posix() for p in VENDOR.rglob("*")
                   if p.is_file() and "__pycache__" not in p.parts} - {"VERSION"}
        changed = sorted(present ^ set(wanted))
        changed += sorted(name for name in present & set(wanted)
                          if hashlib.sha256((VENDOR / name).read_bytes()).hexdigest() != wanted[name])
    except (OSError, ValueError, KeyError, TypeError) as e:
        return f"The vendored copy of Concordance is missing or unreadable: {e}"
    if changed or not wanted:
        return "The vendored copy of Concordance was altered: " + ", ".join(changed or ["no files listed"])
    return None


def concordance(project, *args):
    """Run one Concordance `paper` command. Returns (exit code, what it printed)."""
    try:
        runner = RUNNER or VENDOR / "run.py"
        if not RUNNER and (args[0] == "reading"
                           or args[0] in ("sources", "check") and (project / "ledger.json").is_file()):
            from . import state
            if state.read_json(project / "paper.json").get("ledger", {}).get("schema") == "concordance-paper/2":
                runner = Path(__file__).resolve().parents[1] / "ledger_check.py"
        done = subprocess.run(
            [sys.executable, "-B", str(runner), "paper", *args,
             "--work", str(project / "citations")],
            cwd=project, capture_output=True, encoding="utf-8", errors="replace", timeout=3600,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    except (OSError, subprocess.SubprocessError) as e:
        raise CannotRun(f"Concordance did not run: {e}")
    if done.returncode not in (0, 1):
        raise CannotRun("Concordance could not run:\n" + (done.stdout + done.stderr).strip())
    return done.returncode, done.stdout.strip()


def saved(project, name):
    try:
        return json.loads((project / "citations" / name).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise CannotRun(f"Concordance left no readable citations/{name}: {e}")


# ---- the checking copy -------------------------------------------------------

def squash(text):
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", str(text or "")).casefold()))


def checking_copy(project):
    """render's account of build/check.md, once both built files are what draft.md renders to now."""
    try:
        made = rendering.render(project, write=False)
    except rendering.Findings as e:
        raise Stale(f"draft.md cannot be rendered: {e}")
    for name, key in (("paper.md", "paper"), ("check.md", "check")):
        built = project / "build" / name
        if not built.is_file():
            raise CannotRun(f"there is no build/{name}; run render first")
        if drafting.read_text(built) != made[key].replace("\r\n", "\n"):
            raise Stale(f"build/{name} is not the render of draft.md as it stands; run render again")
    return made


def draft_citations(project):
    """draft.md's citations in order, each with its keys and the note ids named after it."""
    text = drafting.read_text(project / "draft.md")
    tree, _ = drafting.pandoc(["-f", drafting.READER + "-smart", "-t", "json"], text, project)
    doc = drafting.Draft(json.loads(tree))
    drafting.attach_notes(doc)
    return doc.cites


def passages_of(quote):
    """The unbroken stretches of a note's quote that are long enough for Concordance."""
    parts = (p.strip(" .,;:") for p in drafting.CUT.split(quote))
    return [p for p in parts if len(p.split()) >= 4]


def passage_rows(spots, inventory, cites, keys, notes):
    """(rows for passages.json, findings, {passage: note id}).

    `spots` are the citations written into check.md, in order: the n-th one found
    on a line is the n-th one written there.
    """
    findings, source_of, here, unread = [], {}, {}, list(inventory["citations"])
    for line, index, mark in spots:
        found = next((c for c in unread if c["line"] == line and c["text"] == mark), None)
        if found is None:
            names = ", ".join(f"@{i['key']}" for i in cites[index]["items"])
            findings.append(f"Concordance did not read the citation {mark} ({names}) on line {line} of "
                            "build/check.md, so nothing checked it")
            continue
        unread.remove(found)
        here[found["id"]] = [index]
    for cite in unread:           # a name or a link read as a citation beside a numbered one
        here[cite["id"]] = [n for other in inventory["citations"]
                            if (other["line"], other["sentence"]) == (cite["line"], cite["sentence"])
                            for n in here.get(other["id"], [])]
    rows = []
    for cite in inventory["citations"]:
        for rid in cite["reference_ids"]:
            key = keys.get(rid)
            mine = [n for n in here[cite["id"]] if key in [i["key"] for i in cites[n]["items"]]]
            found = []
            for i in (i for n in mine for i in cites[n]["notes"] or []):
                if i not in notes or notes[i]["source"] != key:
                    continue
                parts = passages_of(notes[i]["quote"])
                if not parts:
                    findings.append(f"note {i}: its quote is too short to support a sentence (four words or more "
                                    "without a cut); quote more of the source")
                for part in parts:
                    source_of[part] = i
                    found.append(part)
            if found:
                rows.append({"citation_id": cite["id"], "reference_id": rid,
                             "passages": list(dict.fromkeys(found))})
            elif not mine:
                findings.append(f"the sentence \"{cite['sentence']}\" names @{key}, but draft.md has no citation "
                                "of it there; add one with its note comment, or reword")
    return rows, list(dict.fromkeys(findings)), source_of


def covered(before, after):
    """The sentence a citation mark stands in, without the marks: their numbers shift when a source is added."""
    before = re.sub(rf"(\s*{NUMBERS})+\s*$", "", before)       # marks side by side stand in the same sentence
    before = re.split(NUMBERS, before)[-1].strip()
    spans = drafting.sentences(before, drafting.find_quotes(before)[0], [])
    before = before[slice(*spans[-1])] if spans else before
    if re.search(r"[.!?][\"'\u201d\u2019)]*$", before):
        after = ""
    else:
        after = re.split(NUMBERS, after)[0]
        spans = drafting.sentences(after, drafting.find_quotes(after)[0], [])
        after = after[slice(*spans[0])] if spans else after
    return "".join(c for c in f"{before} {after}".casefold() if c.isalnum())


def standing_refusals(project, inventory, rows, keys):
    """A reviewer's "no" that an edit somewhere else in the paper would otherwise wipe out.

    Concordance drops one when any word of the claim's paragraph changes. Here a "no" stands until
    the cited sentence changes, or one genuinely different passage is tried.
    """
    path = project / "citations" / "review" / "verdicts.json"
    if not path.is_file():
        return []
    refused = {}
    for h in saved(project, "review/verdicts.json").get("history", []):
        if h["verdict"] == "not_supported" and not h.get("kind") and not h.get("quotation"):
            before, _, rest = h["claim"].partition(">>>")
            refused.setdefault(covered(before, rest.partition("<<<")[2]), []).append(h)
    texts = {p["paragraph"]: p["text"] for p in inventory["paragraphs"]}
    given = {}
    for row in rows:
        given.setdefault(row["citation_id"], []).extend(squash(p) for p in row["passages"])
    out = []
    for cite in inventory["citations"]:
        text = texts.get(cite.get("paragraph"))
        said = refused.get(covered(text[:cite["start"]], text[cite["end"]:]), []) if text else []
        sets = [frozenset(squash(p) for p in h["passages"]) for h in said]
        mine = given.get(cite["id"], [])
        same = [h for h, old in zip(said, sets) if all(any(p in o or o in p for o in old) for p in mine)]
        standing = same or (said if len(set(sets)) > 1 else [])
        if standing:
            h = standing[-1]
            names = " and ".join(sorted({h["reviewer"] for h in standing}))
            out.append(f"reviewer {names} said the source does not support \"{cite['sentence']}\": "
                       f"{h['problem'] or 'no reason given'} That stands, whatever else in the paper changed: "
                       "reword that sentence, quote exactly, name a genuinely different note once, or cut it")
    return out


def add_sources(project, keys, records):
    """Give Concordance the files on disk. Returns findings."""
    findings = []
    for rid, key in keys.items():
        record = records[key]
        path = project / str(record.get("file") or "")
        if not path.is_file():
            findings.append(f"@{key}: the source file is missing from sources/{key}/")
            continue
        if hashlib.sha256(path.read_bytes()).hexdigest() != record.get("sha256"):
            findings.append(f"@{key}: {record['file']} changed since it was added; add the source again")
            continue
        why = add_file(project, rid, path, str(record.get("access") or "the paper's sources folder"))
        if why and TOO_SLOW in why and path.suffix == ".pdf":
            text = extracted_text(project, key, record, path)
            why = add_file(project, rid, text, EXTRACTED) if text else \
                f"Its pages.json is not the text of {record['file']}; add the source again."
        if why:
            findings.append(f"@{key}: Concordance would not take the file. {why}")
    return findings


def add_file(project, rid, path, origin):
    """Why Concordance did not take the file, or "" when it did."""
    try:                                     # one unreadable file must not hide every other finding
        code, out = concordance(project, "sources", "--add", rid, str(path.resolve()), "--from", origin)
    except CannotRun as e:
        return str(e)
    return out if code else ""


def extracted_text(project, key, record, original):
    """pages.json as a .txt file, for a PDF too long for Concordance to read; None if it was altered."""
    try:
        saved_pages = json.loads((original.parent / "pages.json").read_text(encoding="utf-8"))
        texts = [p["text"] for p in saved_pages]
        if texts != [p["text"] for p in sourcing.load_pages(original, record)]:
            return None
    except (OSError, ValueError, KeyError, TypeError, sourcing.Refused):
        return None
    path = project / "citations" / "extracted" / f"{key}.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n\n".join(texts), encoding="utf-8")
    return path


def lookup_failed(project):
    """Did a lookup by identifier get no answer (a network fault, not a finding about the source)?"""
    results = saved(project, "steps/references.json").get("results", {})
    return any(r.get("status") == "not_checked"
               and any(": failed (" in str(tried) for tried in r.get("sources_tried") or [])
               for r in results.values())


def left_out_authors(project, keys, records):
    """Records with no author whose DOI names one. Concordance would let the file and the reviewers settle those."""
    out = []
    for rid, result in saved(project, "steps/references.json").get("results", {}).items():
        named = re.search(r'" by ((?:[^"]|"[^"]*")+?)(?: \(\d+\))?(?:, (?:DOI |arXiv:)\S+)? share no named author', str(result.get("note")))
        if named and rid in keys and not (records[keys[rid]].get("authors") or records[keys[rid]].get("editors")):
            out.append(f"@{keys[rid]}: the record names no author, but its registry entry names {named[1]}; add the author")
    return out


def fail_report(project, findings):
    """Concordance wrote a PASS, and our own findings say otherwise: no file may still say PASS."""
    path = project / "citations" / "report.md"
    listed = "\n".join(f"- {f}" for f in findings)
    text = re.sub(r"\A# PASS[^\n:]*:", "# FAIL:", path.read_text(encoding="utf-8"))
    text = re.sub(r"^PASS, ", "Note: ", text, flags=re.M)
    head, _, rest = text.partition("\n")
    path.write_text(f"{head}\n\nThe plugin's own checks refused it. Concordance alone would have passed it.\n{listed}\n{rest}",
                    encoding="utf-8")
    data = saved(project, "report.json")
    data.update(result="FAIL", paper_trail_findings=findings)
    (path.parent / "report.json").write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def plain_words(out, keys, source_of):
    """Concordance's screen, with our source keys, and our way of fixing things."""
    out = re.sub(r"^- the text of R-\w+: paper sources .*\n?", "", out, flags=re.M)
    out = re.sub(r" Add it: paper sources --add .*$", "", out, flags=re.M)
    out = re.sub(r"^- exact supporting passages in .*?\n  \[.*$",
                 "- passages: they are the quotes of the notes named in draft.md; for each sentence above, "
                 "name a note that supports it, reword, or cut", out, flags=re.M)
    out = re.sub(r"add the source's exact words to passages\.json", "name a note that supports it", out)
    out = re.sub(r"\bR-[0-9a-f]{6,}\b", lambda m: f"@{keys[m[0]]}" if m[0] in keys else m[0], out)
    for words, note in source_of.items():
        out = out.replace(f'"{words}"', f'"{words}" (note {note})')
    return out


def check(project, quick):
    """Returns (exit code, lines to print)."""
    work = project / "citations"
    for name in ("report.md", "report.json"):       # never leave an old PASS behind a refusal
        (work / name).unlink(missing_ok=True)
    problem = vendor_problem()
    if problem:
        raise CannotRun(problem)
    records = {s["key"]: s for s in drafting.load_sources(project)}
    notes, _ = drafting.load_notes(project)
    made = checking_copy(project)
    cites = draft_citations(project)
    if made["by_citation"] != [[i["key"] for i in c["items"]] for c in cites]:
        raise CannotRun("the citations in build/check.md are not those of draft.md in order")

    paper = str((project / "build" / "check.md").resolve())
    # The files are copied in afresh each time, so none can outlive the one on disk.
    for folder in ("sources", "extracted"):
        shutil.rmtree(work / folder, ignore_errors=True)
    (work / "sources.json").unlink(missing_ok=True)
    concordance(project, "inventory", "--paper", paper)
    inventory = saved(project, "inventory.json")
    refs = inventory["references"]           # entry n of check.md is the n-th source cited
    if [squash(r["title"]) for r in refs] != [squash(records[k].get("title")) for k in made["keys"]]:
        raise CannotRun("Concordance did not read the reference list of build/check.md as written")
    keys = {r["id"]: key for r, key in zip(refs, made["keys"])}
    findings = add_sources(project, keys, records)
    rows, more, source_of = passage_rows(made["spots"], inventory, cites, keys, notes)
    findings += more + standing_refusals(project, inventory, rows, keys)
    (work / "passages.json").write_text(json.dumps(rows, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    code, out = concordance(project, "check", "--paper", paper, *([] if quick else ["--fresh"]))
    for wait in RETRY_WAITS:
        if code == 0 or not lookup_failed(project):
            break
        time.sleep(wait)       # not --fresh: that would set the reviewers' packets aside
        code, out = concordance(project, "check", "--paper", paper)
    report = saved(project, "report.json")
    if code == 0 and report.get("result") != "PASS":
        raise CannotRun("Concordance exited 0 without a PASS in its report")
    findings += left_out_authors(project, keys, records)
    if findings and code == 0:
        fail_report(project, findings)
        out = re.sub(r"^# PASS[^\n:]*:", "# FAIL, by the findings above:", out, flags=re.M)
        out = re.sub(r"^PASS, ", "Note: ", out, flags=re.M)
    said = [plain_words(out, keys, source_of)]
    if findings:
        said = ["Also in the way:", *(f"- {f}" for f in findings), "", *said]
        code = 1
    if code:
        legend = ", ".join(f"[{n}] @{key}" for n, key in enumerate(made["keys"], 1))
        said += ["", f"Line numbers are those of build/check.md. In it {legend}."]
    return code, said


def add_parser(sub):
    p = sub.add_parser("check-citations", help="the citation gate (Concordance) on build/check.md")
    p.add_argument("--project", default=".")
    p.add_argument("--quick", action="store_true",
                   help="for working rounds: keep stored lookups and reviewer packets")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=run)
    p = sub.add_parser("store-reading", help="store one reviewer's reading against the checked sources")
    p.add_argument("--project", default=".")
    p.add_argument("--reviewer", required=True, choices=("A", "B"))
    for field in ("name", "model", "company", "file"):
        p.add_argument("--" + field, required=True)
    p.set_defaults(func=store_reading)


def store_reading(args):
    problem = vendor_problem()
    if problem:
        raise CannotRun(problem)
    code, out = concordance(Path(args.project).resolve(), "reading", "--reviewer", args.reviewer,
                            "--name", args.name, "--model", args.model, "--company", args.company,
                            "--file", str(Path(args.file).resolve()))
    print(out)
    return code


def run(args):
    project = Path(args.project).resolve()
    try:
        code, lines = check(project, args.quick)
    except Stale as e:
        code, lines = 1, [str(e)]
    except (CannotRun, drafting.CannotRun, rendering.CannotRun, OSError, ValueError, KeyError, TypeError) as e:
        code, lines = 2, [f"Cannot run: {e}"]
    if args.json:
        print(json.dumps({"passed": code == 0, "problems" if code else "messages": lines}, indent=2))
    else:
        print("\n".join(lines))
    return code
