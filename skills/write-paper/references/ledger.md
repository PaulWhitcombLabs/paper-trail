# Approved results from Concordance

The ledger writer supplies a frozen packet of cleared, unpaginated reports and
the SHA256 digest of the exact file through a trusted route. Use a private paper
folder. The packet includes complete report text. Do not send it to anyone
without the necessary permission. The paper tool never opens the ledger.

## Sources and notes

After plan approval, run the following command at the sources stage.

    python3 <paper.py> ledger-import --packet packet.json --sha256 WRITER_DIGEST

Get the expected digest from the writer. Computing a new digest for a changed
file defeats the check. Import once per project. Each report becomes an ordinary
source. Each passage becomes a note with the report line where it appears.
Read the reports and check both sides of the evidence. Do not replace the
imported notes, edit ledger.json or change the source files. Other sources can
be added normally.

Run `check-notes` to check the locations. A `[verified]` line means that the
quote occurs once in the original text and matches the entire cited line,
including spaces. Count from 1, including blank lines. CR, LF and CRLF each
count as one line break. Inspect unchecked locations manually, including
partial or repeated quotes. A `wrong-line` finding stops the check. Return
conflicting evidence to the writer. Matching a line does not verify a claim.

The writer's version 2 packet can include a short PRIMARY internal report.
An independent reader must have checked the complete local .txt or .md original,
its provenance and digest. It needs its own paper clearance, printed title,
byline and year. Keep the writer's exact bytes. Stop for missing attribution,
extracts, web pages, downloads or uncertain origins. A digest cannot establish
who reviewed a file or whether they checked its completeness.

Paper Trail reconstructs the packet from the imported files and checks the
writer's digest again. Only this linked route supplies the report to the bundled
citation check. A label on an ordinary source cannot waive the 1,000-word
minimum. Keep the writer on the full Concordance installation.

## Outline and draft

For each result, put all its note IDs in the outline for the author's review.
Include qualifications and objections. A ledger approval does not replace the
author's plan and outline decisions. Return any change to the claim, evidence
or approved version to the ledger writer. Keep the old project as history and
import the corrected packet into a new project.

After outline approval, run this command at the draft stage.

    python3 <paper.py> ledger-section

It creates draft.md when absent. To insert the findings into an existing draft,
put `<!--ledger-->` on a line of its own once. The command inserts the exact
claim, its support citation and a table of additional supporting, qualifying
and opposing passages. Keep this section intact. The surrounding argument
belongs to the author. Run the standard checks, reviews and finish.

## Return to the writer

Finish uses LibreOffice in a temporary profile and pdftotext to locate the
checked text on the final PDF pages. Report lines and paper pages are distinct.
If the program cannot locate a unique page or link every imported note to its
checked citation, it stops. The same happens if an imported file changes.

Have an independent checker compare each entry of final/ledger-return.json with
the current PDF, formatted citations, checking copy, report and receipt. Confirm
that the PDF, checking copy and report have the recorded SHA256 digests and that
the receipt's output hashes match. The checker sends the verified return file
and its digest back to the writer through an authorized private route. The
writer alone records the return in Concordance against the original plan.
A sample remains a sample. Returning its citation locations approves nothing.
