"""Record a reader's judgement on an outline or draft. Code checks coverage and continuity."""
import argparse
import json
import re
from pathlib import Path

from . import state
from .state import ArgumentProblem as Problem


VERDICTS = ("holds", "holds in part", "does not hold", "these sources cannot tell")
PATHS = {"outline": "reviews/outline.json", "draft": "reviews/argument.json"}
# What a conclusion asserts -> the kinds of premise that can carry it. The reader chooses both
# labels. Code only refuses "follows" when the two declared labels cannot go together.
KINDS = ("instance", "existence", "comparison", "distribution", "ranking", "association", "effect",
         "absence", "not_found", "interpretation")
SUPPORTS = {
    "instance": ("instance",),
    "existence": ("existence", "instance"),
    "comparison": ("comparison",),
    "distribution": ("distribution",),
    "ranking": ("ranking", "distribution"),
    "association": ("association", "comparison", "effect"),
    "effect": ("effect",),
    "absence": ("absence",),
    # A stated limit, or that something is not established, can be drawn from any kind of premise.
    "not_found": KINDS,
    "interpretation": KINDS,
}
COMPARATIVE = ("comparison", "distribution", "ranking")
REASONING_TEXT = ("where", "conclusion", "premise", "locator", "claim_unit", "evidence_unit",
                  "denominator", "time", "inference")
NO_REASONING = ("This review has no structured reasoning record, so it cannot pass, and no earlier final/ is "
                "certified by this version. Earlier files are kept. To upgrade: have the reader add reasoning to "
                "reviews/outline.json and run argument outline --store, get the author's approval of the outline "
                "again, then, if there is a draft, store a draft review with reasoning and run finish.")
SCHEMA = """Every outline and draft review needs a non-empty "reasoning" list, with at least one entry for
the main answer ("point": "answer") and one for each approved point. Each entry is:

  {"point": "answer", "where": "...", "conclusion": "...", "claim_kind": "existence",
   "premise": "...", "locator": "smith-2004-n1, p. 3", "evidence_kind": "instance",
   "claim_unit": "...", "evidence_unit": "...", "denominator": "...", "time": "...",
   "inference": "...", "follows": true}

All text fields must be filled in; write "not applicable" and why where one does not apply.
"follows" is true or false; false also needs "needs". When true, "locator" must name a note
in the packet. claim_kind and evidence_kind are each one of:
  """ + ", ".join(SUPPORTS) + """
When "follows" is true, the evidence_kind must be one the claim_kind accepts:
  """ + "\n  ".join(f"{claim}: {'any' if shown == KINDS else ', '.join(shown)}"
                    for claim, shown in SUPPORTS.items()) + """
interpretation and not_found are for a reading, a stated limit or what is not shown. Do not use
them for a claim of another kind. A not_found premise never establishes an absence.
The full review shape is in agents/argument-reviewer.md."""


def require(condition, message):
    if not condition:
        raise Problem(message)


def words(value):
    return isinstance(value, str) and bool(value.strip())


def digest(value):
    return state.sha(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8"))


def history(data):
    """Review files can move. The chronological record stays with the approvals."""
    log = data.get("argument_log")
    approval = data["approvals"].get("outline")
    if "argument_log" not in data and not (isinstance(approval, dict) and "review" in approval):
        return []  # New paper or a paper from before registered argument reviews.
    require(isinstance(log, dict) and isinstance(log.get("events"), list)
            and log.get("sha256") == digest(log["events"]),
            "The argument history in paper.json is missing or damaged. Restore the record before continuing.")
    return log["events"]


def append(data, kind, **fields):
    events = history(data) + [{"kind": kind, "time": state.now(), **fields,
                               **({"sample": True} if state.is_sample(data) else {})}]
    data["argument_log"] = {"events": events, "sha256": digest(events)}


def remember_thesis(root, data):
    """Keep the words the author started with, even if they later replace the interview."""
    text = (root / "argument.md").read_text(encoding="utf-8-sig")
    append(data, "thesis", claim=state.thesis_text(text))


def evidence(root):
    from . import draft

    try:
        notes, duplicates = draft.load_notes(root)
    except draft.CannotRun as e:
        raise state.PaperError(str(e)) from e
    require(not duplicates, "Resolve duplicate note IDs before reviewing the argument.")
    against = {i: note for i, note in notes.items() if note.get("bears_on") in ("complicates", "contradicts")}
    return notes, against


def remember_evidence(root, data):
    """Do not let a restatement between note-taking and outlining erase contrary evidence."""
    _, against = evidence(root)
    if against:
        append(data, "notes", against=against)


def conclusion(text):
    # An answer written before a later restatement belongs to the earlier claim.
    text = re.split(r"(?im)^[ \t]*#+[ \t]*thesis\b[^\n]*", text)[-1]
    sections = re.findall(r"(?ims)^##[ \t]+Conclusion[ \t]*\n(.*?)(?=^#{1,2}[ \t]|\Z)", text)
    return sections[-1].strip() if sections else ""


def outline_packet(root, data):
    for name in ("argument.md", "outline.md"):
        problem = state.file_problem(root, name, state.is_sample(data))
        if problem:
            raise Problem(problem)
    author, outline = [state.drop_comments((root / name).read_text(encoding="utf-8-sig"))
                       for name in ("argument.md", "outline.md")]
    label = r"\s+".join(map(re.escape, state.SAMPLE.split()))
    author, outline = [re.sub(label, "", text).strip() for text in (author, outline)]
    claim = state.thesis_text(author)
    # Optional title, then the author's actual claim. Never take a heading or a later quotation as the answer.
    first = re.match(r"(?is)(?:#[ \t]+[^\n]*\n\s*)?##[ \t]+Thesis[ \t]*\n", outline)
    require(first and len(re.findall(r"(?im)^#+[ \t]+Thesis\b", outline)) == 1
            and state.thesis_text(outline) == claim,
            "Start outline.md with ## Thesis and the current claim from argument.md, in the author's words.")
    answer = conclusion(author)
    require(conclusion(outline) == answer and len(re.findall(r"(?im)^##[ \t]+Conclusion\b", outline)) <= 1
            and (not answer or not state.is_placeholder(state.drop_blanks(answer), 1)),
            "Copy the author's current ## Conclusion from argument.md exactly, or omit it if they gave none.")

    notes, against = evidence(root)
    bodies = re.findall(r"(?ims)^##[ \t]+Points[ \t]*\n(.*?)(?=^#{1,2}[ \t]|\Z)", outline)
    require(len(bodies) == 1, "Put the points to approve under one ## Points heading in outline.md.")
    points, used = {}, set()
    for key, point in re.findall(r"(?m)^[ \t]*-[ \t]+(P[1-9]\d*):[ \t]+(.+)$", bodies[0]):
        require(key not in points, f"Use {key} only once in outline.md.")
        ids = set(re.findall(r"[\w.-]*[\w-]", point)) & notes.keys()
        require(ids, f"Name the notes that carry point {key} in outline.md.")
        points[key] = point
        used.update(ids)
    require(points, "Give each approved point a line in outline.md, e.g. '- P1: What this shows. source-n1'.")
    earlier = {i: note for event in reversed(history(data)) for i, note in event.get("against", {}).items()
               if note != against.get(i)}
    missing = sorted((earlier.keys() | against.keys()) - used)
    require(not missing, f"Keep contrary evidence on an outline point: {', '.join(missing)}.")
    files = [root / name for name in ("argument.md", "outline.md", "plan.md", "sources.json")]
    files += sorted((root / "notes").glob("*.json"))
    revision = digest({p.relative_to(root).as_posix(): state.sha(p.read_bytes()) for p in files})
    return {"revision": revision, "claim": claim, "conclusion": answer, "points": points,
            "notes": sorted(used), "against": against, "earlier_against": earlier}


def draft_packet(root, data, outline):
    from . import draft

    approval = data["approvals"].get("outline")
    require(isinstance(approval, dict), "Approve the reviewed outline before reviewing the draft.")
    event = reviewed_outline(root, data, outline, approval)
    require((root / "draft.md").is_file(), "draft.md is missing.")
    try:
        _, doc = draft.read_document(root)
    except draft.CannotRun as e:
        raise state.PaperError(str(e)) from e
    draft.attach_notes(doc)
    paragraphs = {}
    for unit in doc.units:
        if unit.get("footnote") or unit["kind"] not in ("para", "other"):
            continue
        text = draft.MARK.sub("", unit["text"]).strip()
        if text:
            paragraphs[str(len(paragraphs) + 1)] = text
    require(paragraphs, "There are no body paragraphs to review in draft.md.")
    cited = {i for cite in doc.cites for i in cite["notes"] or []}
    draft_sha = state.sha((root / "draft.md").read_bytes())
    return {**outline, "draft_sha256": draft_sha, "paragraphs": paragraphs, "cited": sorted(cited),
            "accepted_calculations": [c for c in event["review"]["comparisons"] if c["basis"] == "calculation"],
            "revision": digest([outline["revision"], approval, draft_sha])}


def validate(review, packet, stage):
    require(isinstance(review, dict) and review.get("revision") == packet["revision"],
            "Missing or stale review revision. Read the current argument packet first.")
    require(words(review.get("reviewer")) and review["reviewer"].strip().casefold() != "argument-reviewer"
            and words(review.get("reason")), "Give an individual reader ID and the reason for the verdict.")
    limits = review.get("not_checked", [])
    require(isinstance(limits, list) and all(words(limit) for limit in limits),
            "List anything the reader could not check in not_checked.")
    require(review.get("verdict") in VERDICTS, "Give a verdict: " + ", ".join(VERDICTS) + ".")
    if review["verdict"] == "holds in part":
        require(words(review.get("part")), "Name the part that holds.")
    require(isinstance(review.get("comparisons"), list), "List every comparison, or [] if there are none.")
    for item in review["comparisons"]:
        require(isinstance(item, dict) and item.get("basis") in ("source", "calculation", "unsupported")
                and all(words(item.get(key)) for key in ("claim", "evidence"))
                and (item["basis"] == "unsupported" or words(item.get("measure"))),
                "For each comparison give the claim, basis, explicit measure and evidence.")
    require(isinstance(review.get("findings"), list), "List the argument findings, or [] if there are none.")
    for item in review["findings"]:
        require(isinstance(item, dict) and item.get("effect") in ("thesis", "section", "detail")
                and item.get("kind") in ("does_not_follow", "other")
                and all(words(item.get(key)) for key in ("where", "problem", "evidence", "needs")),
                "Each finding needs effect, kind, where, problem, evidence and needs.")
    require("reasoning" in review, NO_REASONING)
    validate_reasoning(review, packet)
    rechecks = review.get("rechecks", {} if stage == "outline" else None)
    require(isinstance(rechecks, dict) and all(words(v) for v in rechecks.values()),
            "Document each recheck by finding ID and what the fix changed, or give {}.")
    if stage == "draft":
        require(review.get("draft_sha256", packet["draft_sha256"]) == packet["draft_sha256"],
                "The argument review names another draft.")
        mapping = review.get("paragraphs")
        require(isinstance(mapping, dict) and mapping.keys() == packet["paragraphs"].keys()
                and all(p is None or (isinstance(p, str) and p in packet["points"]) for p in mapping.values()),
                "Map every body paragraph to an approved point, or null when none fits.")
        if review["verdict"] != "holds" and not packet["conclusion"]:
            require(any(veto(f) for f in review["findings"])
                    or any(not r["follows"] for r in review["reasoning"]),
                    "Document the unsupported main answer as a thesis finding of kind does_not_follow.")


def validate_reasoning(review, packet):
    """Check the shape and coverage of the reader's reasoning record, not whether it is right."""
    items = review["reasoning"]
    require(isinstance(items, list) and items, "Record the reasoning behind each main conclusion.")
    covered = set()
    notes = set(packet["notes"]) | set(packet.get("cited", []))
    for item in items:
        require(isinstance(item, dict) and all(words(item.get(key)) for key in REASONING_TEXT)
                and isinstance(item.get("follows"), bool),
                "Each reasoning entry needs point, claim_kind, evidence_kind, follows (true or false), "
                + ", ".join(REASONING_TEXT) + ". Write 'not applicable' and why where a field does not apply.")
        point, claim, shown = [item.get(key) for key in ("point", "claim_kind", "evidence_kind")]
        require(isinstance(point, str) and (point == "answer" or point in packet["points"]),
                "Give each reasoning entry an approved point ID, or 'answer' for the main answer.")
        require(isinstance(claim, str) and claim in SUPPORTS and shown in tuple(SUPPORTS),
                "claim_kind and evidence_kind must each be one of: " + ", ".join(SUPPORTS) + ".")
        if item["follows"]:
            require(shown in SUPPORTS[claim],
                    f"A premise declared as {shown} cannot carry a conclusion declared as {claim} "
                    f"({item['where']}). A {claim} conclusion accepts: {', '.join(SUPPORTS[claim])}. "
                    "Set follows to false, or correct a wrongly chosen label.")
            require(set(re.findall(r"[\w.-]*[\w-]", item["locator"])) & notes,
                    f"Name the note that gives the premise in locator ({item['where']}), or set follows to false.")
        else:
            require(words(item.get("needs")), "Say in needs what would resolve a conclusion that does not follow.")
            require(point != "answer" or review["verdict"] != "holds",
                    "The verdict cannot be 'holds' when the main answer does not follow.")
        covered.add(point)
    missing = sorted(({"answer"} | packet["points"].keys()) - covered)
    require(not missing, f"Record the reasoning for: {', '.join(missing)}.")


def latest(data, stage):
    return next((e for e in reversed(history(data)) if e["kind"] == stage), None)


def current(root, data, packet, stage):
    event = latest(data, stage)
    name = PATHS[stage]
    require(event, f"No recorded {stage} review. Have the reader run argument {stage} --store.")
    path = root / name
    require(path.is_file() and state.sha(path.read_bytes()) == event["file"],
            f"{name} is missing or replaced. Restore the recorded review or register a fresh one.")
    review = event["review"]
    if stage == "draft":
        require(event["draft_sha256"] == packet["draft_sha256"],
                "The argument review read an earlier draft. Have the reader review the current draft.md.")
    validate(review, packet, stage)
    if stage == "outline" and review["verdict"] != "holds":
        require(packet["conclusion"],
                "Show the evidence for and against. The author can keep or restate the thesis. "
                "Record their own limited answer under ## Conclusion in argument.md and outline.md.")
    return event


def calculations(review):
    return {(c["claim"], c["measure"], c["evidence"]) for c in review["comparisons"] if c["basis"] == "calculation"}


def veto(finding):
    return finding["effect"] == "thesis" and finding["kind"] == "does_not_follow"


def reviewed_outline(root, data, packet, approval=None):
    event = current(root, data, packet, "outline")
    require_resolved(data, "outline", packet)
    if approval is not None:
        approved = latest(data, "approval")
        require(approval.get("review") == digest(event) and words(approval.get("words"))
                and approved and approved["record"] == approval,
                "The reviewed outline changed. Show it to the author for approval again.")
        if calculations(event["review"]):
            require(words(approval.get("measure_words")), "The author has not accepted this calculation.")
    return event


def approve(root, data, measure_words):
    event = reviewed_outline(root, data, outline_packet(root, data))
    result = {"review": digest(event)}
    if calculations(event["review"]):
        require(words(measure_words), "A calculation by this paper needs the author's explicit acceptance. "
                "Use --measure-words with their exact words.")
        result["measure_words"] = measure_words
    elif measure_words is not None:
        raise Problem("This outline has no calculation for the author to accept.")
    return result


def outstanding(data, stage, packet):
    """An unrelated fresh review never clears a 'does not follow'. Fixes apply to just the rechecked text."""
    result, number = {}, 0
    for event in history(data):
        if event["kind"] == stage:
            number += 1
            review = event["review"]
            if review["revision"] == packet["revision"]:
                for key in review.get("rechecks", {}):
                    result.pop(key, None)
            prefix = f"{stage[0].upper()}{number}."
            info = {"reviewer": review["reviewer"], "version": event.get("draft_sha256", review["revision"])}
            for index, finding in enumerate(review["findings"], 1):
                if veto(finding):
                    result[prefix + str(index)] = {**finding, **info}
            for index, comparison in enumerate(review["comparisons"], 1):
                if comparison["basis"] == "unsupported":
                    result[f"{prefix}C{index}"] = {**info, "kind": "unsupported", "evidence": comparison["evidence"],
                                                  "problem": "Unsupported comparison: " + comparison["claim"]}
            for index, item in enumerate(review.get("reasoning", []), 1):
                if not item["follows"]:
                    # A failed comparative claim stays blocked like any unsupported comparison.
                    kind = "unsupported" if item["claim_kind"] in COMPARATIVE else "does_not_follow"
                    result[f"{prefix}R{index}"] = {
                        **info, "kind": kind, "where": item["where"], "needs": item["needs"],
                        "evidence": f"{item['locator']}: {item['premise']}",
                        "problem": f"Does not follow ({item['claim_kind']} claimed, "
                                   f"{item['evidence_kind']} shown): {item['conclusion']}"}
        elif event["kind"] == "accept" and event["revision"] == packet["revision"]:
            result.pop(event["finding"], None)
    return result


def require_resolved(data, stage, packet):
    pending = outstanding(data, stage, packet)
    if pending:
        raise Problem("Open argument findings: " + " ".join(
            f"{key} ({item['reviewer']}): {item['problem']}" for key, item in pending.items()))


def reviewed_draft(root, data, packet):
    event = current(root, data, packet, "draft")
    review = event["review"]
    require_resolved(data, "draft", packet)
    approved = latest(data, "outline")["review"]
    require(calculations(review) <= calculations(approved),
            "This draft uses a calculation the author did not accept at the outline.")
    unmatched = [i for i, point in review["paragraphs"].items() if point is None]
    require(not unmatched, f"No approved point in paragraph(s) {', '.join(unmatched)}.")
    missing = sorted(set(packet["notes"]) - set(packet["cited"]))
    require(not missing, f"Restore citations for approved evidence: {', '.join(missing)}.")
    return event


def report_section(root, data):
    """Check the final draft and leave the reader's qualifications and author exceptions visible."""
    packet = draft_packet(root, data, outline_packet(root, data))
    review = reviewed_draft(root, data, packet)["review"]
    lines = ["", "## Argument review", "", f"{review['reviewer']}: {review['verdict']}. {review['reason']}"]
    if review["verdict"] == "holds in part":
        lines.append("Part that holds: " + review["part"])
    lines.extend(f"- Not checked by the reader: {limit}" for limit in review.get("not_checked", []))
    for item in review["findings"]:
        if not veto(item):
            lines.append(f"- {item['where']}: {item['problem']}")
    for item in review["reasoning"]:
        lines.append(f"- Reasoning, {item['point']}, {item['where']} (reader's judgement): {item['conclusion']} "
                     f"Premise at {item['locator']}: {item['premise']} "
                     f"{'Follows' if item['follows'] else 'Does not follow'}: {item['inference']}")
    for event in history(data):
        if event["kind"] == "accept" and event["revision"] == packet["revision"]:
            who = "Sample stand-in" if event.get("sample") else "Author"
            lines.append(f"- {event['finding']}: {event['problem']} {who} accepted: {event['words']}")
    return "\n".join(lines) + "\n"


def unique_keys(items):
    result = dict(items)
    require(len(result) == len(items), "The argument review contains duplicate JSON fields.")
    return result


def store(root, data, packet, stage):
    path = root / PATHS[stage]
    require(path.is_file(), f"Write the review to {PATHS[stage]} first.")
    content = path.read_bytes()
    try:
        review = json.loads(content.decode("utf-8"), object_pairs_hook=unique_keys)
    except (ValueError, RecursionError):
        raise Problem(f"{PATHS[stage]} is not a valid JSON review.")
    validate(review, packet, stage)
    previous = latest(data, stage)
    if previous and previous["file"] == state.sha(content):
        return
    fields = {"file": state.sha(content), "review": review}
    if stage == "outline":
        fields.update({k: packet[k] for k in ("claim", "conclusion", "points", "against")})
    else:
        fields["draft_sha256"] = packet["draft_sha256"]
    pending = outstanding(data, stage, packet)
    for key in review.get("rechecks", {}):
        require(key in pending, f"{key} is not an open finding.")
        require(review["reviewer"] == pending[key]["reviewer"], f"Only {pending[key]['reviewer']} can recheck {key}.")
        require(pending[key]["version"] != packet.get("draft_sha256", packet["revision"]),
                f"Recheck {key} on a fixed {stage}. This version has not changed.")
    append(data, stage, **fields)
    state.write_bytes(root / "paper.json", state.encode(data))


def add_parser(sub):
    p = sub.add_parser("argument", help="get a reader packet, store a review or record a specific author decision",
                       epilog=SCHEMA, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("stage", choices=PATHS)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--store", action="store_true", help="register the reader's completed review in reviews/")
    mode.add_argument("--open", action="store_true", help="show standing objections and their readers")
    mode.add_argument("--accept", metavar="ID", help="record the author's acceptance of a named draft finding")
    p.add_argument("--words", help="the author's exact words accepting that finding")
    p.add_argument("--project", default=".")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=run)


def run(args):
    root = Path(args.project).resolve()
    extra, messages = {}, []
    try:
        data = state.load(root)
        stage = args.stage
        require(state.STAGES.index(data["stage"]) >= state.STAGES.index("outline" if stage == "outline" else "review"),
                "Advance to the outline or review stage first.")
        require((args.accept is None and args.words is None)
                or (stage == "draft" and words(args.accept) and words(args.words)),
                "Use argument draft --accept ID --words with the author's explicit response to that finding.")
        outline = outline_packet(root, data)
        packet = outline if stage == "outline" else draft_packet(root, data, outline)
        if args.open:
            pending = outstanding(data, stage, packet)
            lines = [] if args.json else [json.dumps(pending, indent=2, ensure_ascii=False)]
            return state.report(args, 0, lines, open=pending)
        if not args.store and not args.accept:
            lines = [] if args.json else [json.dumps(packet, indent=2, ensure_ascii=False)]
            return state.report(args, 0, lines, packet=packet)
        if args.store:
            store(root, data, packet, stage)
            messages.append(f"Recorded the {stage} review.")
        else:
            current(root, data, packet, "draft")
            pending = outstanding(data, stage, packet)
            require(args.accept in pending, f"{args.accept} is not an open finding.")
            require(pending[args.accept]["kind"] == "does_not_follow",
                    "An unsupported comparison needs a fix and recheck.")
            append(data, "accept", finding=args.accept, problem=pending[args.accept]["problem"],
                   revision=packet["revision"], words=args.words)
            state.write_bytes(root / "paper.json", state.encode(data))
            messages.append(f"Recorded acceptance of {args.accept} for this draft.")
        extra["open"] = outstanding(data, stage, packet)
        if stage == "draft":
            reviewed_draft(root, data, packet)
        else:
            reviewed_outline(root, data, packet)
        return state.report(args, 0, messages, **extra)
    except Problem as e:
        return state.report(args, 1, [*messages, str(e)], **extra)
    except (state.PaperError, OSError, ValueError, ImportError) as e:
        return state.report(args, 2, [f"Cannot run: {e}"])
