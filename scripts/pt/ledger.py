"""Import an exact Concordance packet without giving Paper Trail database access."""
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unicodedata

from . import state


ROLES = {"supports": ("Support", "supports"), "qualifies": ("Qualification", "complicates"),
         "contradicts": ("Objection", "contradicts")}
DIGEST = re.compile("[0-9a-f]{64}")
LINE_BREAK = re.compile(r"\r\n|\r|\n")
PLACE = "<!--ledger-->"
PRIVATE = re.compile(
    r"(?<![a-z])(?:confidential|do[ _-]not[ _-]share|hidden[ _-]test|answer[ _-]key"
    r"|private[ _-]+(?:marker|canary|only|note|data|key|draft|document|report|memo|material|appendix|copy|file|circulation)s?"
    r"|(?:strictly|marked|keep(?: this| it)?|is|are|remain|remains|treat as) private"
    r"|this (?:report|document|draft|memo|note|file|paper|section|appendix) is private)(?![a-z])"
    r"|(?<![a-z])private(?:_\w|-\d|[\])}*_\"' ]*:)|[\[({<] ?private ?[\])}>]"
    r"|/(?:home|users)/|[a-z]:\\users\\|[\w.+-]+@[\w.-]+\.[a-z]{2,}"
    r"|(?<![a-z])(?:xox[baprs]|xapp|gh[pousr]|sk)[_-][a-z0-9_-]{12,}", re.I)
SHOUTED = re.compile(r"(?<![A-Za-z])PRIVATE(?![a-z])")
ALONE = re.compile(r"[\W\d_]*private[\W\d_]*")


def has_marker(text):
    """Explicit privacy markings, contact details, paths and keys, not every use of the adjective."""
    normal = unicodedata.normalize("NFKC", text)
    # Match a single-spaced copy so wrapping cannot split a marker.
    folded = " ".join(normal.split()).casefold()
    return bool(any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in normal if c not in "\n\r\t")
                or PRIVATE.search(folded) or SHOUTED.search(normal)
                or any(ALONE.fullmatch(line) for line in normal.casefold().splitlines()))


class Refused(Exception):
    pass


def require(condition, message="Invalid ledger packet. Ask the writer to check the export."):
    if not condition:
        raise Refused(message)


def positive(n):
    return type(n) is int and n > 0


def check_privacy(text):
    require(not has_marker(text),
            "Private marker or contact detail found. Inspect this material before using it.")


def review_contract():
    """Load just the upstream wire rules, only after the bundle check."""
    from . import checker
    problem = checker.vendor_problem()
    require(not problem, problem)
    path = checker.VENDOR / "scripts" / "concordance" / "reviewed.py"
    spec = importlib.util.spec_from_file_location("reviewed", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def frozen(raw, pin):
    """The expected digest comes independently from the ledger writer, never from this packet."""
    require(state.sha(raw) == pin, "The packet does not match the ledger writer's SHA256.")
    packet = json.loads(raw)
    contract = None
    if packet["schema"] == "concordance-paper/2":
        contract = review_contract()
        require(contract.encode(packet) == raw and set(packet) == {"schema", "reports", "claims", "omissions"})
        require(isinstance(packet["reports"], list) and isinstance(packet["claims"], list)
                and isinstance(packet["omissions"], list) and any("review" in r for r in packet["reports"]))
    require((contract or packet["schema"] == "concordance-paper/1") and packet["claims"])
    reports = {}
    for record in packet["reports"]:
        ident = record["source"]
        require(positive(ident) and ident not in reports and record["format"] in {"txt", "md"})
        require(type(record["year"]) is int and record["authors"])
        if contract and "review" in record:
            require(contract.valid(record), "Invalid review or attribution for a short internal report.")
            check_privacy(record["title"])
            for person in record["authors"]:
                check_privacy(person["family"])
                check_privacy(person["given"])
        else:
            require(len(record["text"].split()) >= 1000)
            if contract:
                require(set(record) == contract.FIELDS - {"review", "for_paper"})
        require(state.sha(record["text"].encode("utf-8")) == record["sha256"], "A result report changed.")
        check_privacy(record["text"])
        reports[ident] = record
    seen, edges, cited = set(), set(), set()
    for claim in packet["claims"]:
        if contract:
            require(set(claim) == {"row", "claim", "revision", "text", "approval", "version", "status", "evidence"})
        require(positive(claim["claim"]) and claim["claim"] not in seen and positive(claim["revision"]))
        require(re.fullmatch(r"[A-Z]{1,4}[0-9]+", claim["row"]) and claim["text"].strip())
        check_privacy(claim["text"])
        require(all(DIGEST.fullmatch(claim[k]) for k in ("approval", "version", "status")))
        seen.add(claim["claim"])
        require(any(e["relation"] == "supports" for e in claim["evidence"]), "An imported claim lacks support.")
        for edge in claim["evidence"]:
            if contract:
                require(set(edge) == {"id", "passage", "source", "source_line", "relation", "quote", "approval"})
            require(positive(edge["id"]) and edge["id"] not in edges and edge["relation"] in ROLES)
            require(positive(edge["passage"]) and positive(edge["source"]) and DIGEST.fullmatch(edge["approval"]))
            text, quote = reports[edge["source"]]["text"], edge["quote"]
            require(text.count(quote) == 1 and len(quote.split()) >= 4 and positive(edge["source_line"])
                    and 1 + len(LINE_BREAK.findall(text, 0, text.index(quote))) == edge["source_line"],
                    "The evidence and its source location do not match.")
            edges.add(edge["id"])
            cited.add(edge["source"])
    require(cited == set(reports))
    if contract:
        rows = [c["row"] for c in packet["claims"]]
        for omitted in packet["omissions"]:
            require(set(omitted) == {"row", "omit"} and re.fullmatch(r"[A-Z]{1,4}[0-9]+", omitted["row"])
                    and omitted["omit"] in {"private", "not-cited", "not-approved", "missing-report",
                                            "needs-check", "superseded"})
            rows.append(omitted["row"])
        require(len(rows) == len(set(rows)))
    return packet


def source_key(report):
    return f"ledger-{report['year']}-report{report['source']}"


def note_id(edge, keys):
    return f"{keys[edge['source']]}-n{edge['id']}"


def prepare(folder, packet):
    """Use normal source ingestion. Materialize only the reports and their checked passages."""
    from . import sources
    keys = {r["source"]: source_key(r) for r in packet["reports"]}
    notes = {k: [] for k in keys.values()}
    for claim in packet["claims"]:
        for e in claim["evidence"]:
            key = keys[e["source"]]
            notes[key].append({"id": note_id(e, keys), "source": key, "page": None,
                               "locator": f"report line {e['source_line']}", "quote": e["quote"],
                               "paraphrase": claim["text"] if e["relation"] == "supports" else e["quote"],
                               "bears_on": ROLES[e["relation"]][1]})
    (folder / "notes").mkdir()
    records = []
    for report in packet["reports"]:
        key = keys[report["source"]]
        original = folder / (key + "." + report["format"])
        original.write_bytes(report["text"].encode("utf-8"))
        meta = {k: report[k] for k in ("title", "year", "authors")}
        record = sources.add_source(folder, {**meta, "type": "report", "key": key,
                                    "access": "Frozen report from Concordance",
                                    "no_identifier": "Internal results report checked from its file"}, original)
        (folder / "notes" / (key + ".json")).write_bytes(state.encode(notes[key]))
        records.append({"source": report["source"], "record": record["record"]})
    index = {"claims": packet["claims"], "reports": records, "files": state.snapshot(folder)}
    if packet["schema"] == "concordance-paper/2":
        # Retain enough to reproduce the writer's exact bytes without another copy of each text.
        index["handoff"] = {"schema": packet["schema"], "omissions": packet["omissions"],
                            "reports": [{k: v for k, v in r.items() if k != "text"} for r in packet["reports"]]}
    return index


def install(root, data, packet, pin):
    from . import sources
    require(data["stage"] == "sources" and not state.approval_problem(root, data, "plan"),
            "Import after approving the plan, at the sources stage.")
    require("ledger" not in data and not os.path.lexists(root / "ledger.json"),
            "This project already has a ledger packet.")
    with sources._locked(root), tempfile.TemporaryDirectory(dir=root) as tmp:
        stage = Path(tmp)
        catalog = root / "sources.json"
        previous = catalog.read_bytes() if catalog.exists() else None
        if previous is not None:
            (stage / "sources.json").write_bytes(previous)
        try:
            index = prepare(stage, packet)
        except sources.Refused as e:
            raise Refused(str(e)) from e
        # Additional, unrelated sources may be added later. Protect only these entries and files.
        index["files"].pop("sources.json")
        for parent in ("sources", "notes"):
            require(not (root / parent).is_symlink(), "A ledger input directory is a link.")
            (root / parent).mkdir(exist_ok=True)
        moves = [(p, root / parent / p.name) for parent in ("sources", "notes") for p in (stage / parent).iterdir()]
        require(all(not os.path.lexists(p) for _, p in moves), "A source or note with this key already exists.")
        index_bytes = state.encode(index)
        data["ledger"] = {"packet_sha256": pin, "index_sha256": state.sha(index_bytes)}
        if "handoff" in index:
            data["ledger"]["schema"] = packet["schema"]
        # Install the index first. An interrupted import remains visible and prevents finishing.
        index_path = root / "ledger.json"
        moved = []
        state.write_bytes(index_path, index_bytes)
        try:
            for source, dest in moves:
                source.rename(dest)
                moved.append((source, dest))
            state.write_bytes(catalog, (stage / "sources.json").read_bytes())
            state.write_bytes(root / "paper.json", state.encode(data))
        except Exception:
            for source, dest in reversed(moved):
                dest.rename(source)
            if previous is None:
                catalog.unlink(missing_ok=True)
            else:
                state.write_bytes(catalog, previous)
            index_path.unlink()
            raise


def read_index(root, data):
    """Bind the source records, pages, notes, evidence and approval IDs to the import."""
    try:
        raw = (root / "ledger.json").read_bytes()
        require(state.sha(raw) == data["ledger"]["index_sha256"], "The ledger index changed.")
        index = json.loads(raw)
        records = state.read_json(root / "sources.json")
        for report in index["reports"]:
            require(records.count(report["record"]) == 1, "An imported ledger source record changed.")
        for name, digest in index["files"].items():
            require(state.sha((root / name).read_bytes()) == digest,
                    "A ledger report, its pages or a note changed. Recheck with the ledger writer.")
        if "handoff" in index or "schema" in data["ledger"]:
            contract = review_contract()
            packet = index["handoff"]
            require(packet["schema"] == data["ledger"]["schema"] == contract.SCHEMA)
            packet["claims"] = index["claims"]
            for r, item in zip(packet["reports"], index["reports"], strict=True):
                record = item["record"]
                require(item["source"] == r["source"] and record["key"] == source_key(r)
                        and record["file"] == f"sources/{source_key(r)}/original.{r['format']}"
                        and all(record[k] == r[k] for k in ("title", "authors", "year", "sha256")))
                r["text"] = (root / record["file"]).read_bytes().decode("utf-8")
            frozen(contract.encode(packet), data["ledger"]["packet_sha256"])
        return index
    except (KeyError, OSError, TypeError, ValueError) as e:
        raise Refused("The ledger index or an imported file is missing or unreadable.") from e


def literal(text):
    """Untrusted prose is displayed as words, never as Markdown markup."""
    return re.sub(r"([\\|\x60*_\[\]#<>@^~$])", r"\\\1", " ".join(text.split()))


def section(index):
    keys = {r["source"]: r["record"]["key"] for r in index["reports"]}

    def cite(e):
        return f"[@{keys[e['source']]}, report line {e['source_line']}]<!--n:{note_id(e, keys)}-->"

    blocks = ["## Findings"]
    for claim in index["claims"]:
        support = next(e for e in claim["evidence"] if e["relation"] == "supports")
        blocks.append(literal(claim["text"]) + " " + cite(support))
        rows = [f"| {ROLES[e['relation']][0]}<!--own--> | “{literal(e['quote'])}” {cite(e)} |"
                for e in claim["evidence"] if e != support]
        if rows:
            blocks.append("\n".join(["| Role<!--own--> | Evidence<!--own--> |", "|---|---|", *rows]))
    return "\n\n".join(blocks) + "\n"


def problems(root, data, require_section):
    try:
        index = read_index(root, data)
        if require_section:
            require((root / "draft.md").is_file(), "Run ledger-section to insert the approved findings.")
            text = (root / "draft.md").read_text(encoding="utf-8")
            check_privacy(data["title"] + "\n" + text)
            require(("\n" + text + "\n").count("\n" + section(index)) == 1,
                    "The ledger section is missing or changed. Preserve the claim, limits and objections.")
    except (OSError, Refused, state.PaperError) as e:
        return [str(e)]
    return []


def insert(root, data):
    require(data["stage"] == "draft" and all(not state.approval_problem(root, data, s)
                                             for s in ("plan", "outline")),
            "Use ledger-section after the outline approval, at the draft stage.")
    index = read_index(root, data)
    outline = (root / "outline.md").read_text(encoding="utf-8")
    keys = {r["source"]: r["record"]["key"] for r in index["reports"]}
    for c in index["claims"]:
        require(all(re.search(r"(?<![\w-])" + re.escape(note_id(e, keys)) + r"(?![\w-])", outline)
                    for e in c["evidence"]), "The approved outline must name all ledger notes.")
    target = root / "draft.md"
    draft = target.read_text(encoding="utf-8") if target.exists() else PLACE
    require(draft.splitlines().count(PLACE) == 1 and draft.count(PLACE) == 1,
            f"To keep existing writing, put {PLACE} on its own line once in draft.md.")
    state.write_bytes(target, draft.replace(PLACE, section(index)).encode("utf-8"))


def normalized(text):
    return " ".join(unicodedata.normalize("NFKC", text).split())


def paginate(folder):
    """Page numbers refer to this fixed PDF, never the reflowable Word document."""
    with tempfile.TemporaryDirectory() as tmp:
        profile = (Path(tmp) / "profile").resolve().as_uri()
        subprocess.run(["libreoffice", "--headless", "--norestore", "-env:UserInstallation=" + profile,
                        "--convert-to", "pdf", "--outdir", str(folder), str(folder / "paper.docx")],
                       check=True, capture_output=True, timeout=90)
    pages = subprocess.run(["pdftotext", "-raw", "-enc", "UTF-8", str(folder / "paper.pdf"), "-"],
                           capture_output=True, check=True, timeout=60).stdout.decode("utf-8").split("\f")
    return [normalized(page) for page in pages]


QUOTES = str.maketrans("“”‘’", "\"\"''")


def pages_of(cited, printed_marks, pages, positions=None):
    """The page of each (words, printed mark) in cited, which is in draft order.

    printed_marks holds what every citation in the draft prints, ledger or not. A split, missing or extra
    copy is refused, as is a mark printed away from its words, such as in a footnote. positions gives each
    cited entry's index in printed_marks, so another copy of its mark cannot stand in for its own.
    """
    def clean(text):
        return normalized(text).translate(QUOTES)

    refusal = "Cannot locate this ledger finding and its printed citation together on a unique PDF page."
    cited = [(clean(words), clean(mark)) for words, mark in cited]
    printed_marks = [clean(mark) for mark in printed_marks]
    pages = [clean(text) for text in pages]
    require(all(words and mark for words, mark in cited), refusal)
    # An extra mark can be what is left of a split copy. Joining the pages also counts a split mark.
    document = " ".join(pages)
    for mark in {mark for _, mark in cited}:
        require(document.count(mark) == sum(other.count(mark) for other in printed_marks), refusal)
    patterns = {(words, mark): "(?=(" + re.escape(words) + r"[\"'.,;:!? ]*" + re.escape(mark) + "))"
                for words, mark in set(cited)}
    copies, ends, offset = {}, {}, 0
    for page, text in enumerate(pages, 1):
        owners = {}
        for (words, mark), pattern in patterns.items():
            for match in re.finditer(pattern, text):
                # One printed mark serves one passage: the longest that ends there.
                rank = match.start(), -len(words), words, mark
                owners[match.end(1)] = min(rank, owners.get(match.end(1), rank))
        previous = 0
        for end, (start, _, words, mark) in sorted(owners.items()):
            require(start >= previous, refusal)
            previous = end
            copies.setdefault((words, mark), []).append(page)
            ends[offset + end] = words, mark
        offset += len(text) + 1
        # Every visible copy of the words must belong to a cited passage.
        for words in {words for words, _ in cited}:
            for match in re.finditer("(?=" + re.escape(words) + ")", text):
                require(any(start <= match.start() and match.start() + len(words) <= start - length
                            for start, length, _, _ in owners.values()), refusal)
    require(all(len(copies.get(key, [])) == cited.count(key) for key in set(cited)), refusal)
    # A passage split between pages must not be replaced by another marked copy of its words.
    flowed = " ".join(text for text in pages if text)  # A blank page must not hide a split.
    for pattern in patterns.values():
        require(len(re.findall(pattern, flowed)) == sum(len(re.findall(pattern, text)) for text in pages),
                refusal)
    if positions is not None:
        # The nth printing of a mark in the draft must be the nth in the PDF, with its own words.
        require(len(positions) == len(cited), refusal)
        for (words, mark), position in zip(cited, positions):
            require(printed_marks[position] == mark, refusal)
            nth = sum(other.count(mark) for other in printed_marks[:position])
            found = [match.end() for match in re.finditer(re.escape(mark), document)]
            require(ends.get(found[nth]) == (words, mark), refusal)
    return [copies[key].pop(0) for key in cited]


def page_of(words, printed, pages):
    """The page of a passage that is cited once."""
    return pages_of([(words, printed)], [printed], pages)[0]


def checked_marks(root, index, pages):
    """Join the checked mark to the same note, source, approved words and rendered page."""
    from . import checker
    made = checker.checking_copy(root)
    draft = checker.draft_citations(root)
    report = checker.saved(root, "report.json")
    require(report["result"] == "PASS" and not report["problems"], "No clear ledger citation report.")
    refs = checker.saved(root, "inventory.json")["references"]
    refs = {key: r["id"] for key, r in zip(made["keys"], refs, strict=True)}
    keys = {r["source"]: r["record"]["key"] for r in index["reports"]}
    checked = {(c["line"], c["text"]): c for c in report["citations"] if c["status"] == "cleared"}
    needed = {}
    for claim in index["claims"]:
        support = next(e for e in claim["evidence"] if e["relation"] == "supports")
        for edge in claim["evidence"]:
            words = claim["text"] if edge == support else edge["quote"]
            needed[note_id(edge, keys)] = claim, edge, words
    result, cited, positions = [], [], []
    for position, (line, n, mark) in enumerate(made["spots"]):
        ids = draft[n]["notes"] or []
        if not any(i in needed for i in ids):
            continue
        require(len(ids) == 1, "An imported note has an ambiguous citation.")
        claim, edge, words = needed[ids[0]]
        key = keys[edge["source"]]
        item = checked.get((line, mark))
        require(item and item["reference_ids"] == [refs[key]] and made["by_citation"][n] == [key]
                and normalized(words) in normalized(item["sentence"]) and made["printed"][n],
                "Cannot match the ledger finding to its checked citation.")
        cited.append((words, made["printed"][n]))
        positions.append(position)
        result.append({"row": claim["row"], "claim": claim["claim"], "revision": claim["revision"],
                       "source": edge["source"], "evidence": edge["id"], "passage": edge["passage"],
                       "source_line": edge["source_line"], "page": None, "check_line": line,
                       "citation_id": item["id"], "reference_id": refs[key], "mark": mark,
                       "printed": made["printed"][n], "sentence": item["sentence"]})
    require(len(result) == len(needed) == len({c["evidence"] for c in result}),
            "Each ledger note must map to one checked citation.")
    printed = [made["printed"][n] or "" for _, n, _ in made["spots"]]
    for entry, page in zip(result, pages_of(cited, printed, pages, positions), strict=True):
        entry["page"] = page
    return result


def write_return(root, data, folder):
    """Called only after every finish check passed, before any output becomes current."""
    index = read_index(root, data)
    check_privacy((folder / "paper.md").read_text(encoding="utf-8"))
    pages = paginate(folder)
    citations = checked_marks(root, index, pages)
    patch = {"schema": "paper-trail-return/1", "sample": state.is_sample(data),
             "export_sha256": data["ledger"]["packet_sha256"],
             "document_sha256": state.sha((folder / "paper.pdf").read_bytes()),
             "checking_copy_sha256": state.sha((root / "build" / "check.md").read_bytes()),
             "report_sha256": state.sha((folder / "citation-report.md").read_bytes()),
             "citations": citations}
    (folder / "ledger-return.json").write_bytes(state.encode(patch))


def add_parser(sub):
    for name, hint in (("ledger-import", "import a frozen Concordance packet at sources"),
                       ("ledger-section", "insert approved result text at the outline's drafting step")):
        p = sub.add_parser(name, help=hint)
        if name == "ledger-import":
            p.add_argument("--packet", required=True, type=Path)
            p.add_argument("--sha256", required=True, help="digest received from the ledger writer")
        p.add_argument("--project", default=".")
        p.add_argument("--json", action="store_true")
        p.set_defaults(func=run)


def run(args):
    root = Path(args.project).resolve()
    try:
        data = state.load(root)
        if args.command == "ledger-import":
            packet = frozen(args.packet.read_bytes(), args.sha256)
            install(root, data, packet, args.sha256)
            return state.report(args, 0, ["Imported ledger evidence. Include every note in the outline."])
        insert(root, data)
        return state.report(args, 0, ["Inserted the frozen findings. Run check-draft and review the result."])
    except Refused as e:
        return state.report(args, 1, [str(e)])
    except (KeyError, TypeError, AttributeError, ValueError):
        return state.report(args, 1, ["Invalid ledger packet or project."])
    except (OSError, state.PaperError) as e:
        return state.report(args, 2, [f"Cannot read or write the paper: {e}"])
