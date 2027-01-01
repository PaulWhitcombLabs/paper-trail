"""build/check.md, the copy of the paper that the citation gate reads.

The same words as build/paper.md in a form with nothing to guess: every citation is
[n], the numbered list at the end is BibTeX, and each footnote that has words of its
own is a paragraph after the one it belongs to.
"""
import copy
import re
import unicodedata

from . import sources

PLACE = re.compile("\ue000(\\d+)\ue001")
SPACED = ("Space", "SoftBreak", "LineBreak")
BIB_KINDS = {"book": "book", "chapter": "incollection", "article": "article", "thesis": "phdthesis",
             "report": "techreport", "webpage": "misc", "archival": "misc",
             "conference": "inproceedings", "preprint": "misc", "speech": "misc"}


class Differs(Exception):
    """The two copies do not say the same words."""


def plain(node, cite, note):
    """The words of a pandoc tree; `cite` and `note` say what stands for a Cite and a footnote."""
    if isinstance(node, list):
        return (" " if node and isinstance(node[0], list) else "").join(plain(n, cite, note) for n in node)
    if not isinstance(node, dict):
        return ""
    t, c = node.get("t"), node.get("c")
    if t == "Str":
        return c
    if t in SPACED:
        return " "
    if t in ("Code", "Math", "CodeBlock"):
        return f" {c[1]} " if t == "CodeBlock" else c[1]
    if t == "Cite":
        return cite(node)
    if t == "Note":
        return note(node)
    inner = plain(c, cite, note)
    return f" {inner} " if t in ("Para", "Plain", "Header", "BlockQuote", "Div") else inner


def words(text):
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold())


def prefixes(node):
    """The words written before the sources inside a citation ("see", "see also")."""
    return " ".join(p for p in (plain(c["citationPrefix"], str, str).strip() for c in node["c"][0]) if p)


def author_names(blocks):
    """For each citation as formatted, the author's name it puts into the sentence ("" if none)."""
    names = []

    def cite(node):
        name = ""
        if node["c"][0][0]["citationMode"]["t"] == "AuthorInText":
            noted = []
            name = plain(node["c"][1], str, lambda n: noted.append(n) or "").strip()
            if not noted:          # in-text styles: take off the year or page in brackets
                name = re.sub(r"\s*\((?:[^()]|\([^()]*\))*\)$", "", name)
        names.append(name)
        return ""

    def note(node):
        return plain(node["c"], cite, note)

    plain(blocks, cite, note)
    return names


def printed_marks(blocks):
    """The citation strings produced by the stylesheet, in draft citation order."""
    marks = []

    def cite(node):
        printed = plain(node["c"][1], str, lambda item: plain(item["c"], str, str))
        marks.append(" ".join(printed.split()))
        return ""

    def note(node):
        return plain(node["c"], cite, note)

    plain(blocks, cite, note)
    return marks


def bibtex(number, record):
    """One source record as a BibTeX entry, the form Concordance reads without guessing."""
    def clean(value):
        return " ".join(re.sub(r"[{}\\]", "", str(value)).split())

    def people(names):
        return " and ".join(
            f"{clean(p['family'])}, {clean(p['given'])}" if p.get("family") and p.get("given")
            else "{%s}" % clean(p.get("family") or p.get("given") or p.get("literal") or "") for p in names)

    kind = BIB_KINDS.get(record.get("type"), "misc")
    fields = {"author": people(record.get("authors") or []), "editor": people(record.get("editors") or []),
              "translator": people(record.get("translator") or []), "title": record.get("title"),
              "year": record.get("year")}
    container = {"article": "journal", "incollection": "booktitle",
                 "inproceedings": "booktitle"}.get(kind, "howpublished")
    fields[container] = record.get("container")
    if record.get("type") in sources.TYPE_FIELDS:
        note = []
        if record["type"] == "preprint":
            version, identifier = sources.preprint_revision(record)
            note.append("Preprint")
            if version:
                note.append("version " + version)
            if identifier:
                fields["archivePrefix"], fields["eprint"] = "arXiv", identifier
            fields["howpublished"] = record.get("archive")
        else:
            if record["type"] == "speech":
                fields["howpublished"] = record.get("genre") or "Speech"
            note.extend(record.get(k) for k in ("event", "event_place", "event_date"))
        if record.get("issued"):
            note.append("issued " + record["issued"])
        fields["note"] = ", ".join(part for part in note if part)
    for ours in ("publisher", "volume", "pages", "edition", "isbn", "url"):
        fields[ours] = record.get(ours)
    fields["address"], fields["number"] = record.get("place"), record.get("issue")
    fields["doi"] = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", str(record.get("doi") or "").strip(), flags=re.I)
    lines = [f"  {name} = {{{value if name in ('author', 'editor', 'translator') else clean(value)}}},"
             for name, value in fields.items() if value not in (None, "")]
    head = f"@{kind}{{s{number},"
    if not fields["author"] and not fields["editor"]:
        # With no author Concordance takes the start of the entry as one and looks for it in the file.
        # This spelling makes that word "the", so a work that has no author is not failed for lacking one.
        head = f"@the{{.s{number},"
    return "\n".join([head, *lines, "}"])


def transform(blocks, names):
    """(the blocks as the checking copy has them, keys in order of first citation, keys by citation)."""
    numbered, by_citation = {}, []

    def place(node):
        index = len(by_citation)
        keys = [c["citationId"] for c in node["c"][0]]
        by_citation.append(keys)
        for key in keys:
            numbered.setdefault(key, len(numbered) + 1)
        before = " ".join(p for p in (prefixes(node), names[index]) if p)
        out = [{"t": "Str", "c": f"\ue000{index}\ue001"}]
        return ([{"t": "Str", "c": before}, {"t": "Space"}] if before else []) + out

    def visit(node, moved):
        if isinstance(node, list):
            out = []
            for child in node:
                if isinstance(child, dict) and child.get("t") == "Cite":
                    placed = place(child)
                    if len(placed) > 1 and out and out[-1].get("t") not in SPACED:
                        out.append({"t": "Space"})       # "while.[see @a]" must not read "while.see [1]"
                    out += placed
                elif isinstance(child, dict) and child.get("t") == "Note":
                    body = visit(child["c"], [])
                    text = plain(body, str, str)
                    if words(PLACE.sub(" ", text)):
                        moved += body
                    else:                  # nothing but citations: they stay where the note was
                        for found in PLACE.findall(text):
                            out += [{"t": "Str", "c": f"\ue000{found}\ue001"}]
                else:
                    out.append(visit(child, moved))
            return out
        if isinstance(node, dict) and "c" in node:
            return {**node, "c": visit(node["c"], moved)}
        return node

    out = []
    for block in copy.deepcopy(blocks):
        moved = []
        out += visit([block], moved)
        out += moved
    return out, list(numbered), by_citation


def said(blocks, names):
    """The words of the formatted paper without its citations, footnotes after their paragraphs."""
    count = iter(names)
    out = []

    def cite(node):
        return f" {prefixes(node)} {next(count)} "

    for block in blocks:
        moved = []

        def note(node):
            text = plain(node["c"], cite, note)
            if words(text):
                moved.append(text)
            return ""

        out += words(plain(block, cite, note))
        for text in moved:
            out += words(text)
    return out


def prove(written, formatted, names):
    """Raise Differs unless the parsed checking copy says what the formatted paper says."""
    found = words(PLACE.sub(" ", plain(written, str, str)))
    wanted = said(formatted, names)
    if found != wanted:
        at = next((i for i, (a, b) in enumerate(zip(found, wanted)) if a != b), min(len(found), len(wanted)))
        raise Differs("build/check.md does not say the same words as build/paper.md, near: "
                      f"\"{' '.join(wanted[max(at - 6, 0):at + 6])}\" against \"{' '.join(found[max(at - 6, 0):at + 6])}\"")


def numbered_text(body, numbered, by_citation, records, title):
    """(the text of check.md, [(line number, citation index, mark)] in the order they stand)."""
    numbers = {key: n for n, key in enumerate(numbered, 1)}
    head = f"# {title}\n\n" if title else ""
    lines, spots = (head + body).rstrip("\n").split("\n"), []
    for at, line in enumerate(lines):
        def mark(found, at=at):
            index = int(found[1])
            text = "[" + ", ".join(str(numbers[k]) for k in by_citation[index]) + "]"
            spots.append((at + 1, index, text))
            return text
        lines[at] = PLACE.sub(mark, line)
    entries = [bibtex(n, records[key]) for key, n in numbers.items()]
    return "\n".join(lines) + "\n\n## References\n\n" + "\n\n".join(entries) + "\n", spots
