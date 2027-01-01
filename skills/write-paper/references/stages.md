# Stage by stage

Contents: plan, sources, notes, outline, draft, review, when something fails.

All commands run from inside the paper folder, and `<paper.py>` is the full path given in
SKILL.md. Every brief below also carries the absolute paper folder and that path.

## plan

1. Brief `source-scout` with the question, thesis, what would count against it, field, date and
   language limits, and sources the author already has. For a broad topic, run two or three
   scouts with separate angles (for example primary material, recent scholarship, the opposing
   case).
2. Write `plan.md`:

       # Plan
       ## Research question
       ## Thesis (copied from argument.md)
       ## What would count against it
       ## Search plan
       (where was searched and what is still to search)
       ## Sources to get
       (one line each: proposed key, work, identifier, primary or secondary, why it is here,
       open copy or needs the author)
       ## Leads not confirmed

   List only works the scout reported as opened under "Sources to get". Include the strongest
   work against the thesis.
3. Show the plan in the conversation. Say that approving it also means the listed open copies
   will be downloaded into the paper folder. Ask what to change, or whether to approve. Wait.
4. `approve plan --words "<their exact words>"`, then `advance`.

Pass the author's words safely, so the shell does not expand anything in them. The closing
`EOF` must start its line, with no spaces before it:

```
python3 "<paper.py>" approve plan --words "$(cat <<'EOF'
their exact words
EOF
)"
```

## sources

1. Brief `source-getter` with the approved source list and any files the author gave you (with
   paths). Run one getter at a time: they all
   write to the same `sources.json`.
2. Give the author the list of what could not be got, with where each might be found (library,
   interlibrary loan, purchase, archive visit). Ask them to supply files or drop the source.
   A wrong file under a key is swapped by the getter with `add-source --replace`, never by
   adding it under a second key. When the file is a different one, its
   claims are reviewed again (citation-gate.md).
3. A source with no text on disk cannot be cited. Do not let anyone cite it from a summary,
   review or abstract as though they had read it.
4. If a dropped or new source changes `plan.md`, show the change and get approval again,
   especially if the one missing is the strongest opposing work.
5. `advance`.

## notes

1. Start one `note-taker` per source, all in parallel (in batches if there are very many). Give
   each only its key, the research question, the thesis and what would count against it.
2. Run `check-notes`. Send each finding back to the note-taker for that source.
3. Read the note-takers' reports. Show the strongest evidence on both sides, including any
   unexpected limits, before outlining. The author may keep their claim or restate it. Preserve
   their starting words and the contrary notes either way. Follow interview.md for later answers.
4. `advance`.

## outline

1. Brief `drafter` in outline mode. The author's current claim comes first. Each numbered
   point must state what the evidence shows and where it stops, with note IDs for both sides.
2. Before approval, brief an independent `argument-reviewer` in outline mode with the field,
   audience and an individual reader ID. Have that reader run `argument outline`, review the
   actual files, write `reviews/outline.json` and run `argument outline --store`. Check the result.
   Keep each reader's ID and session available for rechecks. Never give that ID to a fresh reader.
   The command refuses a review without the reasoning record in `argument-reviewer`. Send a
   refused review back to the same reader before showing any verdict.
   A conclusion marked as not following is an open objection: show its premise, the step and what
   would resolve it. Never change a reader's labels or `follows` answer yourself.
3. Show the verdict and evidence for and against the claim, including what cannot be measured.
   Ask whether the author wants to keep the claim or restate it. Never suggest an answer or
   pressure them to change it. If they retain a claim that holds only in part, fails or cannot
   be judged, ask what they conclude in their own words. Record that under `## Conclusion`
   and keep the tested claim. If they prefer a restatement, append their words under
   `## Thesis`. Preserve all earlier words and evidence. Revise the outline and have the same
   reader document the recheck of each objection from `argument outline --open` on the fixed
   version. An unsupported comparison blocks approval. Seek the missing evidence or take the
   limit back to the author.
4. Show the reviewed outline, gaps, limits and counter-evidence. Ask for changes or approval.
   When the paper uses a calculated measure, show the calculation, scope and limitations and
   ask explicitly whether the author accepts that use. Wait. Changes require another review.
5. `approve outline --words "<their exact words>"` covers the outline, argument and review.
   For a calculation include `--measure-words "<their exact acceptance of that calculation>"`.
   General approval alone cannot stand in for it. Then `advance`.

## draft

1. Brief `drafter` with mode `draft`. One drafter for a short paper. For a long one, one per
   section in order, each told where the earlier text ends.
2. Run `check-draft`. Send findings back to the drafter.
3. If the drafter reports that the approved outline cannot be carried out, take that to the
   author. A changed outline needs approval again.
4. `advance`.

## review

1. Brief a fresh `argument-reviewer` in draft mode with the field, audience and a new reader ID.
   Have them run `argument draft`, read the full draft, map each paragraph to an approved
   point, write `reviews/argument.json` and run `argument draft --store`. Confirm registration
   before another reader replaces the file. If it failed, preserve the file and fix the cause.
   Apply the reasoning record rule from outline step 2 to every draft review, including rechecks.
2. Read the review and `argument draft --open`. Show each objection to the main answer to the
   author, with the evidence. The original reader can clear a named finding by documenting
   their recheck on a fixed draft. Alternatively, only if the author explicitly accepts that
   specific objection on this version, record `argument draft --accept ID --words "<exact reply>"`.
   An unsupported comparison still requires a fix. Other findings go to `drafter` in revise
   mode. New evidence goes through the sources, notes, outline review and author approval first.
3. Brief `prose-editor`, with the writing sample if there is one.
4. Run `check-draft`. Have the drafter restore each missing citation and all contrary evidence.
   A paragraph without an approved point needs a revision or a new outline approved by the author.
5. Have each original reader recheck their own open findings on the revised draft. Require
   the ID and explanation for each fix in their registered review. Brief a fresh reader as in
   step 1 on the current draft without supplying earlier verdicts. Keep earlier records in
   place. Handle findings as in step 2. A clean review never cancels an earlier objection.
   Complete these revisions before citation checks, because edits send claims back to readers.
6. Follow citation-gate.md, which includes the check on uncited sentences and showing the
   author that list (no approval is asked).
7. If `draft.md` has changed since the last argument review read it, in step 5 or 6, repeat step 5:
   each citation is judged on its own, so a paper can pass that gate and still mislead as a whole.
   If a finding calls for an edit, make all the edits together and return to step 6. After two
   repeats, make no more edits for that review unless the author asks: give them the findings still open
   and let them choose. If they ask for edits, one more read follows. Fix what the citation gate refuses as before.
   `finish` blocks a missing, replaced or stale argument review. If the length limit keeps out a
   needed limit or explanation, ask the author for more room. Leave a minor finding that you do not fix in what you tell the author.
8. Run `finish`. It verifies the argument reviews and runs `check-notes`, `check-draft`, `render`,
   `uncited` and `check-citations` on the current files. It writes `final/` only if all pass.
   Read the author the verdict, recorded exceptions and warnings in `final/citation-report.md`.

For older projects, preserve all earlier reviews and unresolved objections before updating the
outline format. Have the original readers register their findings on the current material.
Keep work on hold if an earlier objection cannot be accounted for.

Reviews and approvals made without a reasoning record no longer pass. They stay in `paper.json`,
and an earlier `final/` can still be read, but neither is certified by this version. To upgrade an
unfinished paper: have the reader add the record to the outline review and run
`argument outline --store`, ask the author to approve the outline again, then, if there is a draft,
have it reviewed with the record. Earlier open objections stay open. `finish` on an older finished
paper moves its `final/` to `final-superseded/` and refuses until the same steps are done.

Limits of the reasoning record: the command checks that the answer and every point have an entry,
that the declared labels are compatible and that a step marked as following names a note. It cannot
tell whether the labels or the judgement are right, or whether a conclusion was missed.

## When something fails

- Copy the finding word for word into the brief for the worker that made the thing, with the
  file and note or sentence it concerns.
- Exit code 2, or a missing checker, means the check did not happen. Fix the cause (`doctor`
  helps) or tell the author. Do not continue as if it passed.
- The same check failing the same way twice: stop. Tell the author what fails, the evidence,
  and the choices (for example: supply a better copy, change the claim, drop the claim).
