"""render: draft.md + sources.json -> build/paper.md and build/paper.docx, through pandoc citeproc."""
import functools
import json
import re
import sys
import tempfile
from datetime import date
from pathlib import Path

from . import checkcopy, sources
from .draft import COMMENT, READER, CannotRun, load_sources, pandoc, read_json, read_text, stringify
from .state import SAMPLE, is_sample

STYLES = Path(__file__).resolve().parents[2] / "styles"
HEADINGS = {"chicago-notes": "Bibliography", "chicago-author-date": "References",
            "mla": "Works Cited", "apa": "References"}
TYPES = {"book": "book", "chapter": "chapter", "article": "article-journal", "thesis": "thesis",
         "report": "report", "webpage": "webpage", "archival": "manuscript",
         "conference": "paper-conference", "preprint": "article", "speech": "speech"}
FIELDS = {"title": "title", "container": "container-title", "publisher": "publisher",
          "place": "publisher-place", "volume": "volume", "issue": "issue", "pages": "page",
          "doi": "DOI", "url": "URL", "isbn": "ISBN", "archive": "archive", "edition": "edition",
          "language": "language"}
# Plain Markdown: no pandoc-only syntax and no raw HTML for a later checker to trip on.
WRITER = ("markdown-citations-fenced_divs-native_divs-bracketed_spans-native_spans-raw_attribute"
          "-raw_html-raw_tex-smart-header_attributes-link_attributes-simple_tables")


class Findings(Exception):
    pass


def csl_name(person):
    family, given = person.get("family"), person.get("given")
    if family and given:
        return {"family": family, "given": given}
    return {"literal": family or given or person.get("literal", "")}


def csl_record(source):
    """One paper-trail source record as CSL JSON."""
    kind = source.get("type")
    if kind not in TYPES:
        raise Findings(f"{source['key']}: unknown source type {kind!r}")
    if kind in sources.TYPE_FIELDS:
        problems = sources.record_problems(source)
        if problems:
            raise Findings(f"{source['key']}: " + "; ".join(problems))
    out = {"id": source["key"], "type": TYPES[kind]}
    for ours, theirs in FIELDS.items():
        if source.get(ours) not in (None, ""):
            out[theirs] = str(source[ours])
    if "DOI" in out:
        out["DOI"] = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", out["DOI"].strip(), flags=re.I)
    for ours, theirs in (("authors", "author"), ("editors", "editor"),
                         ("translator", "translator")):
        if source.get(ours):
            out[theirs] = [csl_name(p) for p in source[ours]]
    if source.get("year") not in (None, ""):
        year = str(source["year"])
        out["issued"] = {"date-parts": [[int(year)]]} if year.lstrip("-").isdigit() else {"literal": year}
    # Short forms in Chicago and MLA drop the subtitle and the leading article.
    # Not derived for a work with no author or editor: Chicago would then print the title twice.
    named = "author" in out or "editor" in out
    short = re.sub(r"^(A|An|The)\s+", "", out.get("title", "").split(":")[0].strip()) if named else ""
    short = source.get("short_title") or short
    if short and short != out.get("title"):
        out["title-short"] = short
    if kind == "thesis":
        out["genre"] = source.get("degree") or "Thesis"
    if kind in sources.TYPE_FIELDS and source.get("issued"):
        out["issued"] = {"date-parts": [sources.date_parts(source["issued"])]}
    if kind in ("conference", "speech"):
        if source.get("event"):
            out["event-title"] = source["event"]
        if source.get("event_place"):
            out["event-place"] = source["event_place"]
        if kind == "speech":
            out["genre"] = source.get("genre") or "Speech"
            if "event-place" not in out and "publisher-place" in out:
                out["event-place"] = out.pop("publisher-place")
        elif source.get("event_date"):
            out["event-date"] = {"date-parts": [sources.date_parts(source["event_date"])]}
    if kind == "preprint":
        out["genre"] = "Preprint"
        version, identifier = sources.preprint_revision(source)
        if version:
            out["version"] = version
        if identifier:
            # The styles prefer the DOI to the URL, even when the DOI spans revisions.
            out["number"] = "arXiv:" + identifier
    accessed = source.get("accessed")
    if accessed:
        try:
            if not re.fullmatch(r"\d{4}-\d\d-\d\d", str(accessed)):
                raise ValueError
            day = date.fromisoformat(accessed)
        except (TypeError, ValueError):
            raise Findings(f"{source['key']}: accessed {accessed!r} is not a YYYY-MM-DD date") from None
        out["accessed"] = {"date-parts": [[day.year, day.month, day.day]]}
    if kind == "archival" and "container-title" in out:
        out["archive_collection"] = out.pop("container-title")
    return out


def walk(node, visit):
    """Rebuild the pandoc tree; `visit` returns a list to splice in place of a node, or None."""
    if isinstance(node, list):
        out = []
        for child in node:
            swapped = visit(child) if isinstance(child, dict) and "t" in child else None
            if swapped is None:
                out.append(walk(child, visit))
            else:
                out.extend(walk(swapped, visit))
        return out
    if isinstance(node, dict):
        return {k: walk(v, visit) for k, v in node.items()}
    return node


def drop_comments(node):
    if node["t"] in ("RawInline", "RawBlock") and not COMMENT.sub("", node["c"][1]).strip():
        return []
    return None


def cited_keys(node, keys):
    if isinstance(node, list):
        for child in node:
            cited_keys(child, keys)
    elif isinstance(node, dict):
        if node.get("t") == "Cite":
            keys.update(c["citationId"] for c in node["c"][0])
        cited_keys(node.get("c"), keys)
    return keys


def unwrap(node):
    """Citeproc's Div and Span wrappers would reach the Markdown as syntax or HTML."""
    if node["t"] in ("Div", "Span"):
        return node["c"][1]
    return None


def refuse_loading(node):
    """Images and raw markup can make the output load a file or an address."""
    if node["t"] == "Image":
        raise Findings(f"draft.md has an image, which is not allowed: {node['c'][2][0]!r}")
    if node["t"] in ("RawInline", "RawBlock"):
        raise Findings(f"draft.md has raw HTML or TeX, which is not allowed: {node['c'][1][:60]!r}")
    return None


def dotted_locator(node):
    """APA would print "p. 1.22.4"; an empty locator keeps a classical reference as written."""
    if node["t"] != "Cite":
        return None
    for citation in node["c"][0]:
        text = stringify(citation["citationSuffix"]).strip(" ,{}")
        if re.match(r"\d+(\.\d+)+", text):
            words = []
            for word in [",", "{},", *text.split()]:
                words += [{"t": "Str", "c": word}, {"t": "Space"}]
            citation["citationSuffix"] = words[:-1]
    return None


def join_block_citations(blocks):
    """A citation written just after a block quote belongs at the end of the quotation."""
    out = []
    for block in blocks:
        quote = out[-1] if out else None
        inlines = block["c"] if block["t"] == "Para" else []
        if (quote and quote["t"] == "BlockQuote" and quote["c"] and quote["c"][-1]["t"] == "Para"
                and inlines and inlines[0]["t"] == "Cite"
                and inlines[0]["c"][0][0]["citationMode"]["t"] == "NormalCitation"
                and not any(i["t"] == "Cite" for i in quote["c"][-1]["c"])):
            rest = inlines[1:]
            while rest and (rest[0]["t"] in ("Space", "SoftBreak")
                            or (rest[0]["t"] == "Str" and rest[0]["c"] in (".", ",", ";", ":"))):
                rest = rest[1:]
            quote["c"][-1]["c"] += [{"t": "Space"}, inlines[0]]
            if rest:
                out.append({"t": "Para", "c": rest})
            continue
        out.append(block)
    return out


def cites_in_notes(node):
    """Pandoc parenthesises a citation written inside a footnote. Where it stands as its own clause
    Chicago wants it bare; in mid-sentence the parentheses stay and any inside become brackets."""
    if node["t"] != "Note":
        return None
    for block in node["c"]:
        inlines = block["c"] if block["t"] in ("Para", "Plain") else []
        for i, child in enumerate(inlines):
            if child["t"] != "Cite":
                continue
            words = [w for w in child["c"][1] if w["t"] != "Space"]
            if not (words and words[0]["t"] == words[-1]["t"] == "Str"
                    and words[0]["c"].startswith("(") and words[-1]["c"].endswith(")")):
                continue
            words[0]["c"] = words[0]["c"][1:]
            words[-1]["c"] = words[-1]["c"][:-1]
            before = stringify(inlines[:i]).rstrip()
            if not before or re.search(r"(?:[.!?;:]|\b(?:see|compare|cf\.|also|e\.g\.,))$", before, re.I):
                continue
            walk(child["c"][1], square_brackets)
            words[0]["c"] = "(" + words[0]["c"]
            words[-1]["c"] += ")"
    return None


def square_brackets(node):
    if node["t"] == "Str":
        node["c"] = node["c"].replace("(", "[").replace(")", "]")
    return None


def has_mark(node, end):
    """Does this inline start (end=0) or end (end=-1) with a footnote mark?"""
    if node["t"] == "Note":
        return True
    c = node.get("c")
    if node["t"] in ("Cite", "Link"):
        c = c[1]
    return isinstance(c, list) and bool(c) and isinstance(c[end], dict) and has_mark(c[end], end)


def separate_marks(node):
    """Put a superscript comma between touching footnote marks, or "1" and "2" read as "12"."""
    if isinstance(node, list):
        out = []
        for child in node:
            if (out and isinstance(child, dict) and isinstance(out[-1], dict) and "t" in child
                    and "t" in out[-1] and has_mark(out[-1], -1) and has_mark(child, 0)):
                out.append({"t": "Superscript", "c": [{"t": "Str", "c": ","}]})
            out.append(separate_marks(child))
        return out
    if isinstance(node, dict):
        return {k: separate_marks(v) for k, v in node.items()}
    return node


def heading(level, text):
    words = []
    for word in text.split():
        words += [{"t": "Str", "c": word}, {"t": "Space"}]
    return {"t": "Header", "c": [level, ["", [], []], words[:-1]]}


def is_bibliography_heading(block):
    return (block["t"] == "Header" and " ".join(stringify(block["c"][2]).split()).strip(" :.").lower()
            in {h.lower() for h in HEADINGS.values()})


@functools.lru_cache(maxsize=16)
def citeproc(tree, records, csl, project):
    """Pandoc's formatting of the citations. It takes seconds for the Chicago styles, and finish asks
    for the same one twice (render, then check-citations), so an unchanged one is not done again."""
    with tempfile.TemporaryDirectory() as tmp:
        refs = Path(tmp) / "refs.json"
        refs.write_text(records, encoding="utf-8")
        return pandoc(["-f", "json", "-t", "json", "--citeproc", "--bibliography", str(refs), "--csl", csl],
                      tree, project)


def render(project, write=True):
    """Write build/. Returns {"paper", "check": the two texts, "spots", "keys"}; see checkcopy."""
    paper = read_json(project / "paper.json")
    style = paper.get("style") if isinstance(paper, dict) else None
    if style not in HEADINGS:
        raise CannotRun(f"paper.json style {style!r} is not one of {', '.join(HEADINGS)}")
    sources = load_sources(project)
    by_key = {s["key"]: s for s in sources}
    if len(by_key) != len(sources):
        raise Findings("sources.json has the same key twice")
    source = read_text(project / "draft.md")
    tree = json.loads(pandoc(["-f", READER, "-t", "json"], source, project)[0])
    tree["blocks"] = walk(tree["blocks"], drop_comments)
    if tree.get("meta"):
        raise Findings("draft.md has a metadata block; remove it")
    walk(tree["blocks"], refuse_loading)
    if style == "apa":
        walk(tree["blocks"], dotted_locator)
    tree["blocks"] = join_block_citations(tree["blocks"])

    blocks = tree["blocks"]
    if blocks and is_bibliography_heading(blocks[-1]):
        blocks.pop()  # an empty heading left for the bibliography
    if any(is_bibliography_heading(b) for b in blocks):
        raise Findings("draft.md has its own bibliography section; it is generated, so remove it")
    keys = cited_keys(blocks, set())
    missing = sorted(keys - by_key.keys())
    if missing:
        raise Findings("not in sources.json: " + ", ".join(missing))

    title = str(paper.get("title") or "").strip()
    has_title = bool(blocks) and blocks[0]["t"] == "Header" and blocks[0]["c"][0] == 1
    meta = {"lang": {"t": "MetaString", "c": "en-US"}}
    tree["meta"] = meta

    cited = [csl_record(by_key[k]) for k in sorted(keys)]
    for record in cited:
        if record["type"] == "paper-conference":
            # Without pagination Chicago treats meeting details as proof of a talk.
            # Cite the publication here and keep the meeting in the source and checking copy.
            for field in ("event-title", "event-place", "event-date"):
                record.pop(field, None)
    if style == "mla":  # MLA reads the date of a talk here. Other styles would print it twice.
        for record in cited:
            if record["type"] == "speech" and "issued" in record:
                record["event-date"] = record["issued"]
    if style == "chicago-notes":    # with no author or editor it prints a short title twice over
        for record in cited:
            if "author" not in record and "editor" not in record:
                record.pop("title-short", None)
    records = json.dumps(cited, ensure_ascii=False)
    out, warnings = citeproc(json.dumps(tree), records, str(STYLES / f"{style}.csl"), str(project))
    if re.search("citeproc|citation", warnings, re.I):
        raise Findings("pandoc could not format the citations: " + warnings.strip())
    done = json.loads(out)

    formatted = walk([b for b in json.loads(out)["blocks"]
                      if not (b["t"] == "Div" and b["c"][0][0] == "refs")], unwrap)
    names = checkcopy.author_names(formatted)
    checked, numbered, by_citation = checkcopy.transform(walk(blocks, unwrap), names)

    body = done["blocks"]
    for i, block in enumerate(body):
        if block["t"] == "Div" and block["c"][0][0] == "refs":
            level = min([b["c"][0] for b in body if b["t"] == "Header" and b["c"][0] > 1], default=2)
            body.insert(i, heading(level, HEADINGS[style]))
            break
    if style == "chicago-notes":
        walk(body, cites_in_notes)
    done["blocks"] = separate_marks(walk(body, unwrap))    # not in the checking copy
    done["meta"] = {"lang": meta["lang"]}
    if title and not has_title:
        done["blocks"].insert(0, heading(1, title))
    if is_sample({**paper, "approvals": paper.get("approvals") or {}}):     # not in the checking copy: it is this program's line, not the paper's
        done["blocks"].insert(1 if title or has_title else 0, {"t": "Para", "c": heading(1, SAMPLE)["c"][2]})

    def markdown_of(blocks):
        return pandoc(["-f", "json", "-t", WRITER, "--wrap=none", "--markdown-headings=atx",
                       "--reference-location=section"], json.dumps({**done, "blocks": blocks}), project)[0]

    markdown = markdown_of(done["blocks"])
    copy_text = markdown_of(checked)
    written = json.loads(pandoc(["-f", WRITER, "-t", "json"], copy_text, project)[0])["blocks"]
    try:
        checkcopy.prove(written, formatted, names)
    except checkcopy.Differs as e:
        raise CannotRun(str(e))
    check_text, spots = checkcopy.numbered_text(copy_text, numbered, by_citation, by_key,
                                                title if not has_title else "")
    result = {"paper": markdown, "check": check_text, "spots": spots, "keys": numbered,
              "by_citation": by_citation}
    if "ledger" in paper:
        result["printed"] = checkcopy.printed_marks(formatted)
    if not write:
        return result
    build = project / "build"
    # Unsandboxed because some pandoc builds cannot write docx otherwise; by now the tree holds
    # nothing that loads anything.
    pandoc(["-f", "json", "-t", "docx", "-o", str((build / "paper.docx").resolve())],
           json.dumps(done), project, sandbox=False)
    (build / "paper.md").write_text(markdown, encoding="utf-8")
    (build / "check.md").write_text(check_text, encoding="utf-8")
    return result


def add_parser(sub):
    p = sub.add_parser("render", help="write build/paper.md and build/paper.docx")
    p.add_argument("--project", default=".")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=run)


def run(args):
    project = Path(args.project)
    outputs = [project / "build" / name for name in ("paper.md", "paper.docx", "check.md")]
    code, message = 0, ""
    try:
        (project / "build").mkdir(exist_ok=True)
        for path in outputs:  # never leave an earlier render looking current
            path.unlink(missing_ok=True)
        render(project)
    except Findings as e:
        code, message = 1, str(e)
    except (CannotRun, OSError) as e:
        code, message = 2, str(e)
    if code:
        for path in outputs:
            if path.is_file():
                path.unlink()
    if args.json:
        print(json.dumps({"check": "render", "ok": not code, "error": message or None,
                          "outputs": [] if code else [str(p) for p in outputs]}))
    elif code:
        print(f"render {'failed' if code == 1 else 'cannot run'}: {message}", file=sys.stderr)
    else:
        print("render: wrote " + " and ".join(str(p) for p in outputs))
    return code
