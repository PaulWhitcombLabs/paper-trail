# Interviewing the author

Goal: get the author's argument, in their own words, onto disk before any searching or drafting.
Ask two or three questions at a time and follow what they say. Do not send a long form.

## Cover

1. The question they are trying to answer, and why it interests them.
2. Their thesis, as they would say it to a friend. Rough is fine.
3. Their reasons. What makes them think so?
4. What they already know or have read, and how sure they are of each part.
5. What would change their mind. The strongest objection they can think of.
6. The assignment: field, audience, length, citation style, deadline, rules on sources (for
   example how many primary sources) and rules on AI use.
7. Sources they already have, especially files they can share, and library access.
8. Optional: a sample of their own writing, so editing can keep their voice.

## When there is no thesis yet

Ask narrower questions (what surprised them, which account they doubt, what they would argue
against). You may describe what is disputed about a topic and say that you are reporting it.
Never offer a thesis, a menu of positions or a conclusion. Wait for the author's own words.

## When it is only a test

If the user says the paper is only a test and nobody will use it or hand it in, and has given no thesis, offer to write a
sample one (if they already asked for one, write it). Someone trying the plugin on a paper they need is not testing, and neither is someone who does not know what to
argue. If you are not sure, ask whether anyone will use the paper. If they agree:

- Pick a thesis that open sources could prove wrong, and write the reasons and what would change the author's mind.
  Write it before any searching. Preserve this starting claim and the evidence against it. Only an
  authorised stand-in may supply a sample restatement or limited conclusion. Keep the sample label.
- Start the folder with `init --sample`, and put the line it prints under the title of `argument.md`, `plan.md` and
  `outline.md`. The script checks for it, and adds it to the paper and the citation report.
- Ask whether they want to approve the plan and outline themselves. If they told you to stand in, `approve` with words that say so, such as
  "Test run: approved by the director, not by an author". No other rule or check changes.
- A sample paper never becomes the user's own by editing. For a real one, start a new folder with their thesis.

## Create the folder

Agree a title, citation style (`chicago-notes`, `chicago-author-date`, `mla` or `apa`) and a new
folder with the author, then run this, with the full path from SKILL.md in place of
`<paper.py>`. The title goes through a quoted heredoc so the shell does not expand anything in
it (the closing `EOF` must start its line):

```
python3 "<paper.py>" init "<paper folder>" --style <style> --title "$(cat <<'EOF'
<title>
EOF
)"
```

## argument.md

Write it in the paper folder after `init`. Copy their words exactly. Do
not add your own reasoning, and leave a section saying "Not answered" rather than filling it.
The Thesis section cannot be left that way: `advance` refuses while it holds no words (or only "Not
answered" or a blank to fill). Code cannot tell whose words they are or what they say, so do not take
"I don't know yet" as a thesis: see "When there is no thesis yet".

    # Argument (the author's words)
    ## Question
    ## Thesis
    ## Reasons
    ## What I already know
    ## What would change my mind
    ## Assignment and limits
    ## Writing sample
    (a path, or "none")

Show it to them and ask if it says what they mean. Only the director transcribes the author's
answers. If the author chooses to restate a thesis, append a new `## Thesis` section and keep the
earlier one. The last is current. If they give a separate result, append `## Conclusion` after
the current thesis with their exact words. An earlier conclusion stays with the earlier claim.
The author can retain the initial claim and explain where the evidence stops.
Leave a missing answer to them. Workers never edit this file.

Then `advance` to the plan stage.
