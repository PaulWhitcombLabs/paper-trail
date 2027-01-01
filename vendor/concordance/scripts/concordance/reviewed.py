"""Closed wire contract for independently reviewed short internal originals."""
import hashlib
import json
import re
import unicodedata


SCHEMA = "concordance-paper/2"
FIELDS = {"source", "format", "text", "title", "authors", "year", "sha256", "review", "for_paper"}
INCOMPLETE = re.compile(
    r"https?://|www\.|<[^>]+>|\]\(|\b(?:abstract|excerpt\w*|preview|snippet|truncated|"
    r"landing page|download\w*|full (?:text|article|report)|read more|click here|"
    r"sign in|log ?in|access (?:through|denied)|subscribe|purchase|add to cart|"
    r"captcha|enable javascript|continued on|omitted|do not distribute)\b")


def encode(packet):
    return (json.dumps(packet, sort_keys=True, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def valid(report):
    """The digest binds a second reader's declaration. It cannot prove their judgment."""
    if set(report) != FIELDS or report["for_paper"] is not True:
        return False
    text, title, year = report["text"], report["title"], report["year"]
    authors, source, fmt = report["authors"], report["source"], report["format"]
    if not (type(source) is int and source > 0 and fmt in ("txt", "md")
            and type(year) is int and 1000 <= year <= 9999
            and isinstance(title, str) and title.strip() and isinstance(text, str)
            and len(text.split()) < 1000 and isinstance(authors, list) and authors):
        return False
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    expected = {"origin": "local-internal", "role": "PRIMARY", "complete": True,
                "source": source, "format": fmt, "sha256": digest}
    if report["sha256"] != digest or encode(report["review"]) != encode(expected):
        return False
    names = []
    for author in authors:
        if not (isinstance(author, dict) and set(author) == {"family", "given"}
                and all(isinstance(v, str) for v in author.values()) and author["family"].strip()):
            return False
        names.append(" ".join(filter(None, (author["given"], author["family"]))))
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    folded = " ".join(unicodedata.normalize("NFKC", text).casefold().split())
    return (len(lines) >= 3 and lines[0] in (title, "# " + title)
            and lines[1].casefold() == f"by {', '.join(names)} ({year})".casefold()
            and not INCOMPLETE.search(folded))
