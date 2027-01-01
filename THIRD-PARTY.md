# Third-party notices

paper-trail is released under the MIT License (see LICENSE). The notices below
cover material that comes from elsewhere.

## Quote matcher

`scripts/pt/quotes.py` is adapted from `scripts/check-quotes.py` in
leiverkus/research-superpowers v0.50.1, Copyright (c) 2026 Patrick Leiverkus, MIT License.
Changed: whole-word matching; reads pages.json; no wording difference is treated as extraction
noise.

    MIT License

    Copyright (c) 2026 Patrick Leiverkus

    Permission is hereby granted, free of charge, to any person obtaining a copy
    of this software and associated documentation files (the "Software"), to deal
    in the Software without restriction, including without limitation the rights
    to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
    copies of the Software, and to permit persons to whom the Software is
    furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in all
    copies or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
    IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
    FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
    AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
    LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
    OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
    SOFTWARE.

## Concordance

`vendor/concordance/` is a copy of the Concordance skill by the maintainers of this plugin,
Copyright (c) 2026 Concordance contributors. Concordance is included under the MIT License.
The full notice is in [CONCORDANCE-LICENSE.md](CONCORDANCE-LICENSE.md).

The copy is taken from source commit `7aa5a6f1a1fa00240f1e9f18f8aaaaf4d8222129`, also recorded in
`vendor/concordance/VERSION`. The Concordance release repository is [PaulWhitcombLabs/concordance](https://github.com/PaulWhitcombLabs/concordance/tree/7aa5a6f1a1fa00240f1e9f18f8aaaaf4d8222129).
It is changed upstream, not here.

## Citation styles (CSL)

`styles/*.csl` are unmodified copies from the Citation Style Language styles repository
(https://github.com/citation-style-language/styles), licensed CC BY-SA 3.0
(http://creativecommons.org/licenses/by-sa/3.0/), not under this project's MIT licence. Each file
keeps its full credits and licence text.

- `chicago-notes.csl` (upstream `chicago-notes-bibliography.csl`): Andrew Dunning
- `chicago-author-date.csl`: Andrew Dunning
- `mla.csl` (upstream `modern-language-association.csl`): Sebastian Karcher, Andrew Dunning; contributor Patrick O'Brien
- `apa.csl`: Brenton M. Wiernik, Andrew Dunning; contributor Jay Pfaffman

## Ideas

The agent roles for drafting, source intake and peer review were informed by
reading research-superpowers (MIT). The prompts here were written separately;
no text was copied from it.
