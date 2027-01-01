# Citation gate

`check-citations` puts `build/check.md` through Concordance, a citation checker kept in
`vendor/concordance/`. `render` writes that file beside `paper.md`: the same words, with every
citation as `[n]`, a numbered reference list, and each footnote that has words of its own as a
paragraph after the one it belongs to. Line numbers in findings are those of `check.md`. It is the last check, `finish` runs it, and nothing is finished until it
passes. If it cannot run (exit 2), the paper is not finished: say so, and do not work around it.

It checks that every reference exists (by DOI or link, or else from its file and both
reviewers), that every work's text is on file, and that every quotation is in its source. It
never judges meaning: two separate `claim-checker` agents do, from each passage and the full
text of its source. No code enforces that a source supports a claim. Its work folder is `citations/` in
the paper's folder. You write nothing there but what the commands below store.

**After `add-source --replace` with a different file** the gate asks both reviewers again about the
file and every claim and quotation that rests on it. If the paper was already finished, tell the
author not to use the old `final/`, and run `finish` again after the new reviews.

## A round

1. `check-draft`, then `render`, then `check-citations --quick`, then `uncited`.
2. Fix what they list (see "Who fixes what"), and repeat from 1 after any edit.
3. When `check-citations` lists work for reviewers, run the two reviews below and store the
   answers. When `uncited` lists sentences still to be judged, run "Uncited sentences" below.
4. `check-citations --quick` and `uncited` again. When both pass, show the author the uncited
   sentences (below), then go on with the next step of the review stage in stages.md. `finish`, at its
   end, does a complete fresh check.

Store answers before running the check again. A run without `--quick` looks everything up anew
and rewrites the reviewers' files, so answers written to the old ones no longer match.

The source files and supporting passages are handed over for you: the files are those in
`sources/`, and each passage is the quote of a note named in `draft.md` at that sentence. A PDF
too long for Concordance to read in 60 seconds is given to it as the text in `pages.json`,
labelled as such (each run then takes a minute or more longer). Never edit
`citations/passages.json` or `build/check.md`; both are rewritten.

## The two reviews

Two separate agents, never the drafter or anyone who wrote the text, on different models when
you have them (on models from different companies when you can and are permitted to). Give each a
new folder holding only its own files, never `citations/` itself.

**Ask before another company sees the work.** The readers' folders hold unpublished words and may
hold restricted source text. Before any of it goes to a model from a company other than the one
running this session, tell the author which company would receive what, and wait for an explicit
yes. Choosing a model is not permission. Without a yes, use two separate agents from this
session's company, and report that the reviewers came from one company. If the material may not
be given to two separate readers at all, the paper does not pass. Say so.

Make a fresh folder for each reader in every round, with one `mktemp -d` per reader. It creates a
folder with an unpredictable name that only your user account can open. Run it once for A:

    mktemp -d

Run it again for B:

    mktemp -d

`<A>` and `<B>` below stand for the two printed paths. Shell variables do not survive from one
command to the next, so write each path out in full every time. Then copy each reader's files:

    cp "<paper folder>"/citations/review/*_A* "<A>"/
    cp "<paper folder>"/citations/review/*_B* "<B>"/

Start `paper-trail:claim-checker` for A, and another for B, choosing each one's model, with
only this brief and the folder's full path:

> Follow INSTRUCTIONS_A.md in [folder]. Read nothing outside that folder, and write your answer
> files there.

Say nothing about the paper, what you expect or the other reviewer. Then store what each wrote.
Use `store-reading` so Paper Trail rechecks any imported short report before accepting a link
to it. For verdicts, `<gate>` is `vendor/concordance/run.py` in the plugin folder.

    python3 "<paper.py>" store-reading --project "<paper folder>" --reviewer A --name reviewer-a --model MODEL --company COMPANY --file "<A>/read_A.json"
    python3 "<gate>" paper verdicts --work "<paper folder>/citations" --reviewer A --name reviewer-a --model MODEL --company COMPANY --file "<A>/answers_A.json"

and the same for B as `reviewer-b`. Give the true model and company. Never write or edit an
answer yourself. Store only the files the check says that reviewer still owes. The reviewers judge
each claim against the whole paper, so any edit to its words asks for every claim and quotation
again, in new folders: collect the fixes and make them together.

**Store both reviewers' answers before you change anything.** A "no" binds the paper only once it is
stored, and an edit to the draft or its notes makes the check turn away answers written before it. So
wait for both reviewers, store every file they owe, and only then edit. If a command turns a whole file
away for its form (such as a wrong id or verdict word, or a listed name that is not in its paragraph), nothing in it was stored: keep the folder, and have the same
reviewer correct the form and leave every verdict as it was (a listed name is copied as printed, not dropped). Note its refusals first and check they are still
there after. The same goes for the two readers of uncited sentences below.
The folders hold full copies of the sources. If a copy must be kept, keep it where only your user
account can read it. Otherwise delete a round's folders only after that, in a separate command,
naming only the exact paths `mktemp -d` printed for them.
If a "no" was lost anyway, tell the author which sentence it was about.

If you cannot start two separate agents, the paper does not pass. Say so.

## Uncited sentences

The gate above judges only what is cited. `uncited` lists every sentence that no citation
covers, including headings, footnotes and `own` paragraphs, and writes packets for two readers
in `reviews/uncited/`. Each sentence gets the answer `no_fact`, `argument` or `states_fact`.
The test: could it be settled by looking something up? Then it is a fact. Could it only be argued
with? Then it is argument: an interpretation, comparison, evaluation or conclusion a reader could
dispute by weighing the evidence this paper cites, stated in the paper's own voice. An argument
that carries a fact not cited in the same paragraph is still `states_fact`, and so is a comment
that calls a cited claim false, forged, retracted or later disproved. `argument` passes when both
readers answer `argument` or `no_fact`.

Use two `claim-checker` agents on the same two models and names as the reviews, never anyone who
wrote the text. The permission rule under "The two reviews" applies to these readers too. Give
each a fresh folder of its own, made by a separate `mktemp -d` for that reader, never one used
before. Copy into it only that reader's packet, as named by what `uncited` prints, and give this
brief:

> Judge the uncited sentences in [full path of the packet file], following the instructions in it.
> Read nothing else, and write your answer file in the same folder.

The readers cannot list a folder, so the brief must name the file.

Then store each answer, giving the true model:

    cd "<paper folder>" && python3 "<paper.py>" uncited --store A "<answer file>" --name reviewer-a --model MODEL
    cd "<paper folder>" && python3 "<paper.py>" uncited --store B "<answer file>" --name reviewer-b --model MODEL

A `states_fact` stands: editing other sentences around it, or moving it, does not reopen it unless its
paragraph then has a citation it did not have at the verdict. Do not ask again,
argue with it, add a citation only to reopen it, or swap the reader. Send the sentence to
`drafter` (mode `revise`), which cites it from a note, rewords it so that it states no fact, or
cuts it. Then start the round again from step 1.

**Show the author the list.** Once it passes, show them every uncited sentence, starting with
the ones `uncited` prints under "Claims this paper makes in the author's own voice", and saying
that these stand in the paper with no source behind them, as their own argument or as links. This is
not a third approval stop: do not wait for a yes, and never run `approve` for it. If they ask
for a change, send it to the drafter and run the round again.

## A "no" stands

`not_supported`, `misleading` and a "no" about a source file are final. `check-citations` keeps
listing a refused claim, even after a later yes, until the refused sentence changes or one
different note passes review. Never ask the same reviewer, or a new one, the same question hoping
for a yes. Change the sentence or the quotation, or cut it. For a paraphrase you may instead name one genuinely different note, once.

When the check says a name needs a citation, cite the work again in that sentence or reword it. If it
offers passages in `passages.json` instead, leave that: the plugin rewrites that file on every run.
A sentence saying which works were not read cannot pass, since it names sources with no citation.
Tell the author that outside the paper.

Only two things go back to a reviewer: evidence words the check says are not in the text, to copy again,
and a file turned away for its form, to correct without changing a verdict. Have both corrected and stored
before you run `finish`: it starts the packets afresh, and a corrected answer can then not be stored. It refuses
while the last check still lists such evidence, so run `check-citations --quick` again after storing.

## Who fixes what

| What the check says | Who fixes it |
|---|---|
| A sentence is not supported, a quotation is misleading or not found | `drafter` (mode `revise`): quote exactly, reword to what the source says, or cut |
| No passage, a quote too short to be a passage, a name with no citation | `drafter`; `note-taker` if a longer or different quote is needed |
| `uncited`: a sentence `states_fact` | `drafter` (mode `revise`): cite it from a note, reword, or cut |
| Reference details wrong, or not found | `source-getter`: correct the record from the real work with `add-source --replace`, or cut it and every claim on it |
| No source text, or the file is not the work | `source-getter`, with a file it finds or the author gives: `add-source --replace` puts it under the same key. Then `note-taker` redoes that source's notes |
| A lookup "could not be checked" for a work with a DOI or link | Usually the network. It is asked again twice by itself; if it still fails, run the check later. Stored answers are kept |

Tell the author about any claim you cut, and the report's first lines and labels (for example
"reviewers from one company", or works confirmed only from their file). Those works rest on the
file the author or you supplied, so compare each entry's year and names with that file.

## Known limits of the gate

Do not fix these by deleting a citation just to quiet them. Where the advice does not work, tell
the author what fails and why.

- A name or body next to "said", "proposed", "argues" and the like, or an author named in a
  sentence that does not cite every listed work by that person, is held until both reviewers
  call it `not_a_source`. A reviewer who calls it a source fails the paper: cite the work in
  that sentence, or reword.
- A link to a library or archive catalogue page fails when the page's title is much longer than
  the work's. If the copy really is that one, the record can say where it is held in `archive`
  instead of `url`; the work then rests on its file and the reviewers. Tell the author.
- A source with a link and no author, such as an unsigned web page, passes only if the link opens,
  the page's title matches, the page names no author the record leaves out, and both reviewers
  agree. (At a PDF link the title is not read; at a DOI the registry must name no author.) If the
  check says the page or the DOI names someone, add that name to the record as it is given. Never
  invent an author, or drop one to use this rule. If the link is blocked or dead, use another
  source or cut what rests on it, and tell the author.
- The record's title must be printed near the start of the file. Letters and minutes often carry
  no catalogue title: use words that are printed there and honestly identify the document (its
  heading, or its number and date as printed). If there are none, tell the author it cannot pass
  yet. Never type a title into a source file.
- Under 1,000 words only a [reviewed internal ledger report](ledger.md) can pass.
- The year of a work confirmed only from its file is not checked by the tool.
- A chapter whose catalogue record puts the chapter number in the title is reported as wrong.

## What a pass means

Every cited work was confirmed, its text was on file, every quoted word was in it, two AI
reviewers found each use supported, and two found that no uncited sentence states a fact. Page numbers are not checked by this gate, the reviewers
can be wrong, and a pass does not show that the argument or the sources are right.

`finish` writes `final/citation-report.md`. Read it and tell the author every warning in it, in
plain words (for example reviewers from one company or on the same model, or works confirmed
only from their file).
