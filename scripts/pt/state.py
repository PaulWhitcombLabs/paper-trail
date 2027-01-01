"""A paper's stages, the author's approvals, and finishing."""
import argparse
import contextlib
import hashlib
import importlib
import io
import json
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path

STAGES = ("question", "plan", "sources", "notes", "outline", "draft", "review", "finished")
STYLES = ("chicago-notes", "chicago-author-date", "mla", "apa")
# Every file of a paper started with `init --sample` carries this line.
SAMPLE = "Sample: an agent wrote this thesis to test paper-trail. It is not the author's view."
# Which files each approval covers.
APPROVALS = {"plan": ("plan.md",), "outline": ("outline.md", "argument.md")}
CHECKS = {"check-notes": "notes", "check-draft": "draft", "render": "render", "uncited": "uncited",
          "check-citations": "checker"}
# How a check that passes starts a line it wants the author to see.
WARNING_PREFIXES = {"check-notes": "[note] ", "check-draft": "warn  "}
# Warnings most papers have many of, listed by kind after the rest: (how each reads, what to call them).
ROUTINE = (
    (r"check-notes: (.*?): locator .*: locator not checked by code", "locator(s) not checked by code, in note(s)"),
    (r"check-draft: draft\.md: (.*): no citation; marked as the author's own reasoning",
     "paragraph(s) with no citation, marked as the author's own reasoning"),
)
INPUT_FILES = ("paper.json", "argument.md", "plan.md", "sources.json", "outline.md", "draft.md", "ledger.json")
INPUT_DIRS = ("sources", "notes", "reviews")  # Not citations/: check-citations writes there, and it is kept.
# `uncited` rewrites these on every run. The answers beside them are inputs.
NOT_INPUTS = ("reviews/uncited/packet_A.json", "reviews/uncited/packet_B.json")
WRITE_THESIS = ("Only the author can write the thesis: ask them for it, and put their words under "
                "a '## Thesis' heading, with no blanks left to fill.")
# Chinese, Japanese and Thai write no spaces between words, so each character counts as one.
UNSPACED = re.compile("[\u0e00-\u0e7f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
                      "\uff66-\uff9f\U00020000-\U0003ffff]")
# Anything in brackets, but not a link.
BRACKETED = re.compile(r"\{[^{}]*\}|<(?!https?:)[^<>\s][^<>]*>|\[[^\[\]]*\](?![(\[])")
# In brackets in a thesis, these make it a blank left to fill. Other bracketed words are the author's.
INSTRUCTION = re.compile(r"(?i)\b(you|your|insert|thesis|here|placeholder|fill in)\b|^.\s*[xyz]\s*.$|"
                         r"^.\s*((the|a|an) )?(claim|topic|reason|cause|effect|argument|position|answer|outcome)"
                         r"s?( ?\d)?\s*.$")


class PaperError(Exception):
    """Cannot run. The message is shown to the person as it is."""


class ArgumentProblem(Exception):
    """A missing decision, a finding, or a stale argument review."""


def argument_checker():
    # Keep finish available to retire an old final/ even when the argument module cannot load.
    try:
        return importlib.import_module("pt.argument")
    except Exception as e:
        raise PaperError(f"The argument checker cannot run: {e}") from e


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read_json(path):
    try:
        return json.loads(path.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        raise PaperError(f"{path.name} is missing from {path.parent}.")
    except (OSError, ValueError, RecursionError) as e:
        raise PaperError(f"{path.name} cannot be read: {e}")


def load(root):
    data = read_json(root / "paper.json")
    if not (isinstance(data, dict) and data.get("schema") == 1
            and isinstance(data.get("title"), str) and data.get("style") in STYLES
            and data.get("stage") in STAGES and isinstance(data.get("approvals"), dict)):
        raise PaperError("paper.json is not a valid paper-trail file (schema, title, style, stage, approvals).")
    return data


def encode(data):
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def write_bytes(path, content):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".write-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def drop_comments(text):
    return re.sub(r"<!--.*?(-->|\Z)", " ", text, flags=re.S)


def is_placeholder(text, words=5, blank=r"<[^<>]*>|\[[^\[\]]*\]|\{[^{}]*\}"):
    """True when a text holds no real writing yet: only headings, comments, blanks to fill or TODOs."""
    text = drop_comments(text)
    text = re.sub(r"(?i)\bnot answered\b", " ", text)  # What the interview writes for a skipped question.
    if re.search(r"\b(TODO|TBD|FIXME)\b|(?i:lorem ipsum)", text):
        return True
    body = " ".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    body = re.sub(blank, " ", body)
    count = len(re.findall(r"[^\W\d_]{2,}", UNSPACED.sub(" ", body))) + len(UNSPACED.findall(body))
    return count < words


def drop_blanks(text):
    """`text` without the bracketed instructions left to fill."""
    return BRACKETED.sub(lambda m: " " if "@" not in m[0] and INSTRUCTION.search(m[0]) else m[0], text)


def thesis_text(text):
    """The current (last) Thesis section, or empty if it has no real writing.

    The section ends at a heading of the same or a higher level, or at another of the interview's.
    """
    text = re.sub(r"\s+".join(map(re.escape, SAMPLE.split())), " ", text)
    parts = re.split(r"(?m)^[ \t]*(#.*)$", drop_comments(text))  # [before, heading, body, heading, body, ...]
    sections = list(zip(parts[1::2], parts[2::2]))
    for n in reversed(range(len(sections))):
        heading, body = sections[n]
        if not re.match(r"(?i)#+\s*thesis\b", heading):
            continue
        level = len(heading) - len(heading.lstrip("#"))
        for lower, more in sections[n + 1:]:
            if len(lower) - len(lower.lstrip("#")) <= level or re.match(
                    r"(?i)#+\s*(question|reasons|what i already know|what would change my mind|assignment and limits|"
                    r"writing sample|conclusion)[\s#]*$", lower):
                break
            body += f"\n{lower}\n{more}"
        original = body.strip()
        body = re.sub(r"(?m)^\s*(\(.*\)|_+)\s*$", "", body)  # An instruction in parentheses, or a rule.
        kept = drop_blanks(body)
        # Three words, and at least one of them outside brackets.
        if (kept == body and "___" not in body and not is_placeholder(body, 1)
                and not is_placeholder(body, 3, blank=r"(?!)")):
            return original
        break
    return ""


def has_thesis(text):
    return bool(thesis_text(text))


def is_sample(data):
    """A test paper. An approval given for one keeps it a test, whatever happens to the flag."""
    return bool(data.get("sample")) or any(isinstance(a, dict) and a.get("sample") for a in data["approvals"].values())


def file_problem(root, name, sample=False):
    path = root / name
    argument = name == "argument.md"
    write_thesis = WRITE_THESIS if not sample else (
        "This paper is a test, so an agent writes it, under a '## Thesis' heading, with no blanks left to fill.")
    if not path.is_file():
        return f"{name} is missing." + (f" {write_thesis}" if argument else "")
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as e:
        return f"{name} cannot be read: {e}"
    text, labels = re.subn(r"\s+".join(map(re.escape, SAMPLE.split())), " ", drop_comments(text))
    if argument and not has_thesis(text):
        return f"{name} has no thesis. {write_thesis}"
    if is_placeholder(drop_blanks(text), 3, blank=r"(?!)") if argument else is_placeholder(text):
        return f"{name} is empty or still a placeholder. Write a few real sentences in it, outside the headings."
    if sample and not labels:
        return f"This paper is a test, and {name} does not say so. Put this line under its title: {SAMPLE}"
    if labels and not sample:
        return (f"{name} says this paper is a test, but it was not started as one. Start a test with init --sample; "
                "for a real paper, the author writes a new thesis.")
    return None


def approval_problem(root, data, which):
    """Why this approval does not count right now, or None."""
    record = data["approvals"].get(which)
    files = record.get("files") if isinstance(record, dict) else None
    if not isinstance(files, dict) or not str(record.get("words") or "").strip():
        return f"The {which} is not approved."
    changed = [name for name in APPROVALS[which]
               if not (root / name).is_file() or files.get(name) != sha((root / name).read_bytes())]
    if changed:
        if which == "outline":
            return f"{', '.join(changed)} changed. Review the outline again before asking for approval."
        return f"{', '.join(changed)} changed since the {which} was approved. Ask the author to approve it again."
    if which == "outline":
        argument = argument_checker()
        try:
            argument.reviewed_outline(root, data, argument.outline_packet(root, data), record)
        except ArgumentProblem as e:
            return str(e)
    return None


def approval_problems(root, data):
    """Every approval that is stale, or missing though the paper is past its stage."""
    stage = STAGES.index(data["stage"])
    found = [approval_problem(root, data, which) for which in APPROVALS
             if which in data["approvals"] or stage > STAGES.index(which)]
    if "ledger" in data or os.path.lexists(root / "ledger.json"):
        from . import ledger
        found += ledger.problems(root, data, require_section=stage >= STAGES.index("draft"))
    return [p for p in found if p]


def source_problems(root):
    if not (root / "sources.json").is_file():
        return ["sources.json is missing."]
    sources = read_json(root / "sources.json")
    if not isinstance(sources, list) or not sources:
        return ["sources.json lists no sources."]
    problems = []
    for source in sources:
        key = source.get("key") if isinstance(source, dict) else None
        if not isinstance(key, str) or not re.fullmatch(r"\w[\w-]*", key):
            problems.append(f"sources.json has a record with a bad key: {key!r}")
            continue
        try:
            pages = read_json(root / "sources" / key / "pages.json")
            ok = any(str(page.get("text") or "").strip() for page in pages)
        except (PaperError, TypeError, AttributeError):
            ok = False
        if not ok:
            problems.append(f"Source {key} has no page text (sources/{key}/pages.json).")
    return problems


def run_check(command, root):
    """Run another part's command. Returns (exit code or None if it could not run, its output)."""
    out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="replace", write_through=True)
    code = None
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            module = importlib.import_module("pt." + CHECKS[command])
            parser = argparse.ArgumentParser(prog="paper.py")
            module.add_parser(parser.add_subparsers())
            args = parser.parse_args([command, "--project", str(root)])
            code = module.run(args)
        except (Exception, SystemExit) as e:
            print(f"{type(e).__name__}: {e}")
    output = out.buffer.getvalue().decode("utf-8", "replace").strip()
    return (code if type(code) is int else None), output


def missing_checks(commands):
    missing = []
    for command in commands:
        try:
            importlib.import_module("pt." + CHECKS[command])
        except Exception as e:
            missing.append(f"{command} cannot run: module pt.{CHECKS[command]} is not available ({e}).")
    return missing


def warnings_in(command, output):
    prefix = WARNING_PREFIXES.get(command)
    # Not splitlines: a quotation may hold U+2028 and the like.
    return [f"{command}: {line.rstrip()[len(prefix):]}" for line in output.split("\n")
            if prefix and line.startswith(prefix)]


def sort_warnings(warnings):
    """(the others, [(kind, ids or places)] for the routine ones that occur)."""
    others, routine = [], {}
    for warning in warnings:
        for pattern, kind in ROUTINE:
            m = re.fullmatch(pattern, warning, re.S)
            if m:
                routine.setdefault(kind, []).append(m[1])
                break
        else:
            others.append(warning)
    return others, list(routine.items())


def warnings_section(warnings):
    """For final/citation-report.md: what the checks noted without failing."""
    if not warnings:
        return ""
    others, routine = sort_warnings(warnings)
    return "\n".join(["", "## Warnings nobody has cleared", "",
                      "The checks noted these and passed anyway. Nobody has looked into them or cleared them: "
                      "check each one against the draft and its source.", "",
                      *(f"- {w}" for w in others),
                      *(f"- {len(places)} {kind}: {'; '.join(places)}" for kind, places in routine)]) + "\n"


def check_problem(command, code, output):
    if code == 0:
        return None
    what = "could not run" if code is None or code == 2 else "did not pass"
    return f"{command} {what}." + (f"\n{output}" if output else "")


def report(args, code, lines, **extra):
    if args.json:
        print(json.dumps({"passed": code == 0, **extra, "problems" if code else "messages": lines}, indent=2))
    else:
        print("\n".join(lines))
    return code


def init(args, root):
    if not args.title.strip():
        raise PaperError("The title is empty.")
    if os.path.lexists(root / "paper.json"):
        raise PaperError(f"{root} already holds a paper.json. Nothing was changed.")
    for name in ("build", "final", "citations"):
        if os.path.lexists(root / name):
            raise PaperError(f"{root} already holds {name}. The build/, final/ and citations/ folders belong to "
                             "paper-trail. Use a dedicated new paper folder and keep personal copies out of "
                             "build/, final/ and citations/. Nothing was changed.")
    root.mkdir(parents=True, exist_ok=True)
    data = {"schema": 1, "title": args.title.strip(), "style": args.style,
            "stage": "question", "approvals": {}, "checks": {}, **({"sample": True} if args.sample else {})}
    write_bytes(root / "paper.json", encode(data))
    if args.sample:
        print(f"Started a test paper in {root}. Put this line in argument.md, plan.md and outline.md; "
              f"the paper and its report get it by themselves: {SAMPLE}")
        return 0
    print(f"Started the paper in {root}. Next: the author writes their thesis in argument.md.")
    return 0


def approve(args, root):
    data = load(root)
    which, words = args.which, args.words.strip()
    if not words:
        raise PaperError("--words is empty. Record what the author actually said.")
    if STAGES.index(data["stage"]) < STAGES.index(which):
        return report(args, 1, [f"The paper is at the {data['stage']} stage; the {which} comes later."])
    problems = [p for p in (file_problem(root, name, is_sample(data)) for name in APPROVALS[which]) if p]
    if problems:
        return report(args, 1, ["Not approved.", *problems])
    extra = {}
    measure_words = getattr(args, "measure_words", None)
    if which == "outline":
        argument = argument_checker()
        try:
            extra = argument.approve(root, data, measure_words)
        except ArgumentProblem as e:
            return report(args, 1, ["Not approved.", str(e)])
    elif measure_words is not None:
        return report(args, 1, ["--measure-words applies only to a reviewed outline."])
    data["approvals"][which] = {"words": words, "time": now(), **extra,
                                "files": {name: sha((root / name).read_bytes()) for name in APPROVALS[which]},
                                **({"sample": True} if is_sample(data) else {})}
    if which == "outline":
        argument.append(data, "approval", record=data["approvals"][which])
    write_bytes(root / "paper.json", encode(data))
    return report(args, 0, [f"Recorded a stand-in's approval of the {which}, for a test." if is_sample(data) else
                            f"Recorded the author's approval of the {which}."])


def advance(args, root):
    data = load(root)
    stage = data["stage"]
    problems = approval_problems(root, data)
    if stage in ("review", "finished") and not problems:
        hint = "Run finish." if stage == "review" else "The paper is already finished."
        return report(args, 1, [f"There is nothing to advance to. {hint}"], stage=stage)
    if stage in APPROVALS and stage not in data["approvals"]:
        problems.append(approval_problem(root, data, stage))
    if stage == "question":
        problems += filter(None, [file_problem(root, "argument.md", is_sample(data))])
    code = 1
    if not problems and stage == "sources":
        problems = source_problems(root)
    command = {"notes": "check-notes", "draft": "check-draft"}.get(stage)
    if not problems and command:
        problems = missing_checks([command])
        if problems:
            code = 2
        else:
            result, output = run_check(command, root)
            if result != 0:
                problems = [check_problem(command, result, output)]
                code = 1 if result == 1 else 2
    if problems:
        return report(args, code, [f"Still at {stage}.", *problems], stage=stage)
    data = load(root)
    if stage == "question":
        argument_checker().remember_thesis(root, data)
    elif stage == "notes":
        argument_checker().remember_evidence(root, data)
    data["stage"] = STAGES[STAGES.index(stage) + 1]
    write_bytes(root / "paper.json", encode(data))
    return report(args, 0, [f"Moved from {stage} to {data['stage']}."], stage=data["stage"])


def snapshot(root):
    """sha256 of every input file, by path inside the paper's folder."""
    paths = [root / name for name in INPUT_FILES if (root / name).exists()]
    seen = set()
    for name in INPUT_DIRS:
        for folder, subfolders, files in os.walk(root / name, followlinks=True):
            real = os.path.realpath(folder)
            if real in seen:
                subfolders.clear()
                continue
            seen.add(real)
            paths += [Path(folder) / f for f in files]
    try:
        names = {p.relative_to(root).as_posix(): p for p in sorted(paths)}
        return {name: sha(p.read_bytes()) for name, p in names.items() if name not in NOT_INPUTS}
    except OSError as e:
        raise PaperError(f"An input file cannot be read: {e}")


def output_hashes(folder):
    """sha256 of every file in a finished folder, except the receipt and hidden files."""
    files = {p.relative_to(folder).as_posix(): p for p in sorted(folder.rglob("*")) if p.is_file()}
    return {name: sha(p.read_bytes()) for name, p in files.items()
            if name != "receipt.json" and not any(part.startswith(".") for part in name.split("/"))}


def changed_files(before, after):
    return sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))


def remove(path):
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def set_aside(root):
    """Move an older final/ out of the way first, so no refusal or crash can leave it looking current."""
    final = root / "final"
    if not os.path.lexists(final):
        return None
    number, old = 1, root / "final-superseded"
    while os.path.lexists(old):
        number += 1
        old = root / f"final-superseded-{number}"
    final.rename(old)
    with contextlib.suppress(OSError, ValueError, TypeError):
        receipt = json.loads((old / "receipt.json").read_text(encoding="utf-8"))
        receipt["superseded"] = now()
        write_bytes(old / "receipt.json", encode(receipt))
    return old


def finish(args, root):
    try:
        data = load(root)
    except PaperError:
        # Retire only a final/ we wrote: a wrong --project must not move someone's folder.
        if (root / "final" / "receipt.json").is_file():
            set_aside(root)
        raise
    old = set_aside(root)
    if data["stage"] == "finished":
        data["stage"] = "review"
        write_bytes(root / "paper.json", encode(data))
    code, lines = attempt(root, data)
    if code:
        note = [f"The earlier finished copy was moved to {old.name}/."] if old else []
        return report(args, code, ["Not finished.", *lines, *note])
    if old:
        remove(old)
    others, routine = sort_warnings(lines)
    note = [f"{len(others)} warning(s) nobody has cleared are listed in final/citation-report.md."] if others else []
    if routine:
        note.append(f"{sum(len(places) for _, places in routine)} routine notice(s) are listed "
                    f"{'there too' if others else 'in final/citation-report.md'}.")
    return report(args, 0, ["Finished. Every check passed; the paper is in final/.", *note])


def owed_answers(root):
    """Answers the last citation check sent back: their evidence is not in the text as copied.

    `finish` starts the reviewers' packets afresh, and a corrected copy could then not be stored.
    """
    work = root / "citations"
    if (work / "review" / "verdicts.json").is_file() and not (work / "report.json").is_file():
        return ["The last citation check stopped before its report, so a reviewer may still owe a corrected answer. "
                "Run render, then check-citations --quick, before finish. Nothing was checked now."]
    try:
        problems = json.loads((work / "report.json").read_text(encoding="utf-8"))["problems"]
        owed = [f"line {p['line']}: {p['what']}" for p in problems if p["kind"] == "evidence_not_in_text"]
    except (OSError, ValueError, KeyError, TypeError):
        return []           # nothing to go by: the check itself will say
    return owed and ["A reviewer still owes a corrected answer. Have the same reviewer copy the words exactly, store the "
                     "file, and run check-citations --quick until this is gone. Then run finish. Nothing was checked now.",
                     *owed]


def attempt(root, data):
    """Run every check and, only if all pass on unchanged files, write final/.

    Returns (code, problems), or (0, the warnings of the checks) when final/ was written.
    """
    owed = owed_answers(root)
    if owed:
        return 1, owed
    remove(root / "build")  # Only what render writes this time may be copied.
    remove(root / "citations" / "report.md")  # Only this run's report may be copied.
    before = snapshot(root)
    problems = approval_problems(root, data)
    problems += [approval_problem(root, data, which) for which in APPROVALS if which not in data["approvals"]
                 and STAGES.index(data["stage"]) <= STAGES.index(which)]
    if data["stage"] != "review":
        problems.append(f"The paper is at the {data['stage']} stage. Stages cannot be skipped: advance to review.")
    problems += source_problems(root)
    missing = missing_checks(CHECKS)
    if problems or missing:
        return (2 if missing else 1), problems + missing
    try:
        argument_report = argument_checker().report_section(root, data)
    except ArgumentProblem as e:
        return 1, [str(e)]

    results, warnings = [], []
    code = 0
    for command in CHECKS:
        result, output = run_check(command, root)
        results.append({"check": command, "result": result, "time": now()})
        if result != 0:
            problems.append(check_problem(command, result, output))
            code = max(code, 1 if result == 1 else 2)
        else:
            warnings += warnings_in(command, output)
    changed = changed_files(before, snapshot(root))
    if changed:
        problems.append(f"Files changed while the checks ran: {', '.join(changed)}. Run finish again.")
        code = code or 1
    if not problems and not (root / "build" / "paper.md").is_file():
        problems.append("render reported success but wrote no build/paper.md.")
        code = 2
    if not problems and not (root / "citations" / "report.md").is_file():
        problems.append("check-citations reported success but wrote no citations/report.md.")
        code = 2
    if problems:
        return code, problems
    uncited = importlib.import_module("pt.uncited")
    try:
        report_text = (root / "citations" / "report.md").read_text(encoding="utf-8") + uncited.report_section(root)
        report_text += argument_report + warnings_section(warnings)
        if is_sample(data):
            report_text = f"{SAMPLE}\n\n{report_text}"
    except Exception as e:
        return 2, [f"The citation report could not be written: {e}"]
    data = load(root)
    data["stage"] = "finished"
    data["checks"] = {r["check"]: {"result": r["result"], "time": r["time"]} for r in results}
    state_bytes = encode(data)
    tmp = Path(tempfile.mkdtemp(dir=root, prefix=".final-"))
    try:
        # check.md is the citation gate's copy, not part of the paper; the receipt records what it read.
        shutil.copytree(root / "build", tmp, dirs_exist_ok=True, ignore=shutil.ignore_patterns("check.md"))
        (tmp / "citation-report.md").write_text(report_text, encoding="utf-8")
        if "ledger" in data:
            from . import ledger
            try:
                ledger.write_return(root, data, tmp)
            except ledger.Refused as e:
                return 1, [str(e)]
            except Exception as e:
                return 2, [f"Cannot produce the ledger citation return: {e}"]
        # paper.json is recorded as it will be once marked finished, so it matches the file on disk.
        receipt = {"schema": 1, "time": now(), "checks": results,
                   "inputs": {**before, "paper.json": sha(state_bytes)},
                   "argument_history_sha256": data["argument_log"]["sha256"],
                   "outputs": output_hashes(tmp), **({"sample": True} if is_sample(data) else {})}
        if (root / "build" / "check.md").is_file():
            receipt["checking_copy_sha256"] = sha((root / "build" / "check.md").read_bytes())
        (tmp / "receipt.json").write_bytes(encode(receipt))
        changed = changed_files(before, snapshot(root))
        if changed:
            return 1, [f"Files changed while final/ was being written: {', '.join(changed)}. Run finish again."]
        tmp.chmod(0o755)
        tmp.rename(root / "final")
        write_bytes(root / "paper.json", state_bytes)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp)
    return 0, warnings


def final_is_current(root):
    try:
        receipt = json.loads((root / "final" / "receipt.json").read_text(encoding="utf-8"))
        return (not receipt.get("superseded") and receipt["inputs"] == snapshot(root)
                and receipt["argument_history_sha256"] == load(root)["argument_log"]["sha256"]
                and receipt["outputs"] == output_hashes(root / "final"))
    except (OSError, ValueError, KeyError, AttributeError, PaperError):
        return False


NEXT = {
    "question": "the author writes their thesis in argument.md, then advance.",
    "plan": "write plan.md, have the author approve it, then advance.",
    "sources": "add each source with add-source, then advance.",
    "notes": "take notes with exact quotes until check-notes passes, then advance.",
    "outline": "review outline.md with argument outline, have the author approve it, then advance.",
    "draft": "write draft.md until check-draft passes, then advance.",
    "review": "register the argument draft review, resolve any open findings, then run finish.",
    "finished": "nothing. The paper is in final/.",
}


def status(args, root):
    data = load(root)
    stage = data["stage"]
    waiting, step = [], NEXT[stage]
    if is_sample(data):
        step = step.replace("the author writes their thesis", "write the sample thesis and its label")
    stale = approval_problems(root, data)
    if (STAGES.index(stage) >= STAGES.index("outline") and (stale or "outline" not in data["approvals"])
            and not approval_problem(root, data, "plan")):
        argument = argument_checker()
        try:
            event = argument.reviewed_outline(root, data, argument.outline_packet(root, data))
            waiting = ["your approval of outline.md and argument.md."]
            step = "show the author the reviewed outline and ask for approval."
            if argument.calculations(event["review"]):
                waiting.append("Your explicit decision on the calculation.")
        except ArgumentProblem as e:
            step = str(e)
    elif stale:
        waiting, step = stale, "show the author what changed and ask for approval again."
    elif stage == "question" and file_problem(root, "argument.md", is_sample(data)):
        waiting = ["the sample thesis and its label, in argument.md." if is_sample(data) else
                   "your thesis, in your own words, in argument.md."]
    elif stage == "plan" and stage not in data["approvals"] and not file_problem(root, "plan.md", is_sample(data)):
        waiting = ["your approval of plan.md."]
    if stage == "finished" and not final_is_current(root):
        step = "final/ is out of date or was edited (or is missing). Run finish again."
    lines = [f"Stage: {stage}.", f"Waiting on you: {' '.join(waiting) or 'nothing.'}", f"Next: {step}"]
    if args.json:
        print(json.dumps({"stage": stage, "waiting": waiting, "next": step}, indent=2))
    else:
        print("\n".join(lines))
    return 0


COMMANDS = {"init": init, "status": status, "approve": approve, "advance": advance, "finish": finish}


def add_parser(sub):
    # Import and insert are stage transitions. Neither opens a live ledger.
    from . import ledger
    ledger.add_parser(sub)
    p = sub.add_parser("init", help="start a paper")
    p.add_argument("dir")
    p.add_argument("--title", required=True)
    p.add_argument("--style", required=True, choices=STYLES)
    p.add_argument("--sample", action="store_true", help="a test: an agent writes the thesis, and every file says so")
    p.set_defaults(func=run, state_command="init")
    for name, about in (("status", "where the paper stands"), ("approve", "record the author's approval"),
                        ("advance", "move on one stage"), ("finish", "run every check and write final/")):
        p = sub.add_parser(name, help=about)
        if name == "approve":
            p.add_argument("which", choices=tuple(APPROVALS))
            p.add_argument("--words", required=True, help="what the author said")
            p.add_argument("--measure-words", help="the author's separate acceptance of a calculated comparison")
        p.add_argument("--project", default=".")
        p.add_argument("--json", action="store_true")
        p.set_defaults(func=run, state_command=name)


def run(args):
    root = Path(args.dir if args.state_command == "init" else args.project).resolve()
    try:
        return COMMANDS[args.state_command](args, root)
    except (PaperError, OSError, ArgumentProblem, ImportError) as e:
        if getattr(args, "json", False):
            return report(args, 2, [f"Cannot run: {e}"])
        print(f"Cannot run: {e}")
        return 2
