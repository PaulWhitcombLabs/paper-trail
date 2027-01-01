# paper-trail

A Claude plugin that runs a research paper with a team of agents. The agents draft from your own
argument. It stops for your approval of the plan and of the outline. A finished paper needs
current argument reviews and passing citation checks.

> **It has not yet taken a real paper all the way to finished.** There is no guarantee that yours
> will get there, or that a finished paper is right. Read the sources yourself before you use it.

Version 0.1.0 is an early, lightly tested release. It was written with history, political science,
theology and similar fields in mind, where the work rests on books, archives and disputed
readings. Nothing limits it to those.

## What you need

- Claude Code (or another Claude app that runs plugins with agents and shell commands)
- Python 3.11 or newer, as `python3`
- `pandoc` 2.15 or later (or the Python package `pypandoc_binary`)
- `pdftotext` (part of Poppler; for example `apt install poppler-utils` or
  `brew install poppler`)
- Network access to find and download sources and to look up DOIs and links
- A digital copy with readable text of every source you cite
- `libreoffice`, only if the paper uses
  [approved Concordance evidence](skills/write-paper/references/ledger.md)

The plugin needs no API keys of its own. A full paper uses many agents and a lot of tokens.
The citation checker, Concordance, is included
([licence](CONCORDANCE-LICENSE.md)).

## Install

Use one of these two ways.

**From GitHub.** Inside Claude Code:

    /plugin marketplace add PaulWhitcombLabs/paper-trail
    /plugin install paper-trail@paper-trail

This installs what the repository holds at that moment. For exactly version 0.1.0, use the ZIP.

**From the ZIP.** Download `paper-trail-0.1.0.zip` and `paper-trail-0.1.0.zip.sha256` into the
same folder. In that folder, check the download, then extract it into a folder you will keep:

    sha256sum -c paper-trail-0.1.0.zip.sha256
    unzip paper-trail-0.1.0.zip -d /path/to/keep

On macOS use `shasum -a 256 -c` instead of `sha256sum -c`. Then, inside Claude Code:

    /plugin marketplace add /path/to/keep/paper-trail
    /plugin install paper-trail@paper-trail

Or try the extracted folder for one session:

    claude --plugin-dir /path/to/keep/paper-trail

Then say you want to write a paper, or run `/paper-trail:write-paper`.

## A walk-through

1. **Interview.** It asks for your question, your thesis, your reasons, what you already know
   and what would change your mind. Your words are saved in `argument.md`.
2. **Plan.** A scout looks for sources, including the best case against you. **It stops:** you
   read the plan and approve it or change it. Approving it lets it download the listed open
   copies.
3. **Sources.** It gets legal, open copies and tells you what it could not get. You supply those
   files or drop them.
4. **Notes.** One agent reads each source and records exact quotations with page numbers. Code
   checks the quotations against the text.
5. **Outline.** A reader weighs the evidence for and against your claim. **It stops:** you keep
   your claim or restate it in your own words, decide what follows and whether to use any
   comparison calculated for this paper, and approve the outline.
6. **Draft and review.** A reader checks every body paragraph against an approved point. An
   objection that the main answer does not follow stays open until the same reader documents
   a fix or you explicitly accept that objection on this version. Unsupported comparisons cannot
   be accepted; they need a fix.
7. **Finish.** The checks run again on the files as they stand. Only if all pass is the paper
   copied to `final/`, with `receipt.json` listing what was checked and `citation-report.md`
   listing warnings. Nothing here publishes or submits your paper.

Everything is kept in the paper's folder, so you can close the session and later ask to resume
the paper there. Citation styles: Chicago notes, Chicago author-date, MLA and APA.

**Just trying it out?** If you say the paper is only a test that nobody will use or hand in, and
you have no thesis, it can write a sample one. Every file, the finished paper and its report say
so. The other rules and checks still apply. For a real paper, start a new folder with your thesis.

## Two different checks

A paper can cite every sentence correctly and still argue badly, so these are separate. Passing
both guarantees neither a sound argument, a complete search nor good reading of the sources.

### Argument

A reader reviews the argument at the outline and again on the finished draft, recording a
verdict, objections, comparisons and, for the draft, the point each paragraph serves. Both
reviews also need written reasoning for the main answer and for every approved point: the
conclusion, its premise, where the premise comes from and the step between them.

- Code refuses a review if that reasoning is missing, empty or incomplete. A step marked as
  following must cite a note in the packet of material given to the reader.
- The reader labels the kind of conclusion and the kind of evidence. Code refuses a step marked
  as following when the labels do not match, such as a claim about a majority that rests only
  on a comparison.
- **Matching labels do not guarantee sound reasoning.** Code cannot tell whether the premise is
  true or the step is right, or even careful.
- A step marked as not following stays open until the same reader documents a fix. On a draft,
  you may instead explicitly accept it, unless it claims a comparison, share or ranking.
- The reader is an AI and can miss a weak step, a rival explanation or contrary evidence.
- Reader IDs and your own words are only as faithful as the people and agents recording them.

**Already have a paper reviewed without this reasoning?** It cannot finish until you redo the
reviews. Have the reader add the reasoning to the outline review and store it again, then
approve the outline again. If there is a draft, have its review redone with reasoning too, then
run the finishing checks. Your earlier files are kept, but this version does not certify an
earlier `final/` copy.

### Citations

Concordance looks up each reference by its DOI or link, or else confirms it from its file.
Every quotation must be in its source, and two separate AI reviewers judge every use of a source
from the supporting passage and the full text. One "no" stops the paper. Two AI readers also
check that no uncited sentence states a fact, and you are shown those sentences.

- **Whether a source supports a claim is judged by an AI, and it can be wrong** in both
  directions. Code only matches quotations against the text.
- Code does not always catch a quotation that leaves out a limiting word such as "not" or
  "only if".
- Page numbers are not checked. Compare them with the source.
- A work confirmed only from its file is only as good as that file, and its year is not checked.
- An online source with no named author passes only if its link opens, its title matches and
  the page names no author your entry leaves out.
- Under 1,000 words, only a [reviewed internal ledger report](skills/write-paper/references/ledger.md)
  can pass.
- Some honest papers fail: for example on long catalogue page titles, titles not printed in the
  file, or a name beside a reporting verb. Chinese, Japanese and Thai quotations cannot yet
  serve as evidence for a paraphrase. See the
  [citation gate notes](skills/write-paper/references/citation-gate.md).

The search can also miss important work, especially older, non-English, unpublished or poorly
indexed material. The hook that blocks edits to `final/` and `paper.json` guards against
accidents; it is not security.

## What leaves your machine

- **To the models you use:** source text, your argument, notes and drafts. Do not add material
  you are not allowed to share that way, such as restricted archival or personal data.
- **To other models:** the citation reviewers are meant to run on different models, from
  different companies where possible. The plugin does not enforce a permission step for this.
  Before unpublished material (yours or someone else's) goes to an external model, make sure
  you have permission, and tell it which models it may use.
- **To web services and sites:** search queries, and requests to the sites that hold the
  sources. Queries can reveal your topic or thesis.
- **Reference metadata:** the citation check sends DOIs, arXiv identifiers and links to services
  such as doi.org, Crossref, DataCite and arXiv, and opens the linked pages.

## AI use

Rules about AI in writing differ between schools, courses, journals and publishers. Find yours,
follow them, and disclose your use. You are responsible for what you submit.

## Licence

MIT. See `LICENSE`, and `CONCORDANCE-LICENSE.md` for the checker. The citation styles in
`styles/` are CC BY-SA 3.0, and other third-party material is listed in `THIRD-PARTY.md`.
