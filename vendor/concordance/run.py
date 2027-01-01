#!/usr/bin/env python3
"""Concordance launcher — the one entry point for everything in this skill.

Resolves its own location, puts ``scripts/`` on ``sys.path``, re-execs into a
new enough interpreter if the one that started it is too old, and dispatches to
a subcommand. No PYTHONPATH, no working directory to be in, no shell-specific
syntax:

    python3 run.py acceptance --out ./proof
    python3 run.py check --db ./workspace.sqlite3 --corpus ./corpus/
    python3 run.py review --db ./workspace.sqlite3 queue
    python3 run.py api --db ./workspace.sqlite3 --port 8000
    python3 run.py mcp --db ./workspace.sqlite3 --agent-actor 2
    python3 run.py seed --db ./workspace.sqlite3
    python3 run.py paper check --paper ./paper.md --work ./work
    python3 run.py py ./your_script.py            # your own script, package importable
    python3 run.py -c "import concordance; print(concordance.__version__)"

Stdlib only. Requires Python 3.11 or newer; if the interpreter running this
file is older, it looks for a newer one on PATH and re-execs into it.
"""

from __future__ import annotations

import os
import runpy
import shutil
import subprocess
import sys

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
from pathlib import Path

MIN_VERSION = (3, 11)
HERE = Path(__file__).resolve().parent
SCRIPTS = HERE / "scripts"

SUBCOMMANDS = {
    "acceptance": ("acceptance", None),
    "check": ("concordance.attribution_check", None),
    "review": ("concordance.review", None),
    "transfer": ("concordance.transfer", None),
    "api": ("concordance.api", None),
    "mcp": ("concordance.mcp_server", None),
    "seed": ("fixtures.seed", None),
    "paper": ("concordance.paper", None),
    "refs": ("concordance.references", None),
    "quote": ("concordance.quote", None),
}

USAGE = """usage: python3 run.py <command> [args...]

commands:
  acceptance   run the sealed goldset acceptance proof
  check        re-derive attribution verdicts from the corpus
  review       human review CLI (queue, show, approve, reject, withdraw, status)
  transfer     exchange approved report evidence and checked citations with Paper Trail
  api          serve the localhost HTTP API
  mcp          serve the stdio MCP server
  seed         seed a ledger from the bundled fixture
  paper        check a paper's quotations, citations and references
  refs         check that every entry of a bibliography exists
  quote        check one quotation against one source file
  py FILE      run your own Python file with the concordance package importable
  -c CODE      run inline Python with the concordance package importable

Every command runs from any working directory in any shell.
Run a command with --help for its own options."""


def _reexec_if_needed() -> None:
    """Re-exec into a Python >= MIN_VERSION if this one is too old."""
    if sys.version_info >= MIN_VERSION:
        return
    if os.environ.get("CONCORDANCE_REEXEC"):
        sys.exit(
            "concordance needs Python %d.%d or newer; re-exec already tried and "
            "this interpreter is %s" % (*MIN_VERSION, sys.version.split()[0])
        )
    wanted = "%d.%d" % MIN_VERSION
    for name in ("python3.13", "python3.12", "python3.11", "python3", "python"):
        exe = shutil.which(name)
        if not exe:
            continue
        try:
            out = subprocess.run(
                [exe, "-c", "import sys;print('%d.%d' % sys.version_info[:2])"],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        parts = out.stdout.strip().split(".")
        if len(parts) != 2 or not all(p.isdigit() for p in parts):
            continue
        if (int(parts[0]), int(parts[1])) < MIN_VERSION:
            continue
        env = dict(os.environ, CONCORDANCE_REEXEC="1")
        os.execve(exe, [exe, str(Path(__file__).resolve()), *sys.argv[1:]], env)
    sys.exit(
        "concordance needs Python %s or newer; this interpreter is %s and no "
        "newer one was found on PATH" % (wanted, sys.version.split()[0])
    )


def _dispatch(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0

    cmd, rest = argv[0], argv[1:]

    if cmd == "-c":
        if not rest:
            sys.exit("run.py -c needs code to run")
        sys.argv = ["-c", *rest[1:]]
        exec(compile(rest[0], "<run.py -c>", "exec"), {"__name__": "__main__"})
        return 0

    if cmd in ("py", "python"):
        if not rest:
            sys.exit("run.py py needs a script path")
        script = Path(rest[0]).resolve()
        if not script.is_file():
            sys.exit("no such script: %s" % rest[0])
        sys.path.insert(1, str(script.parent))
        sys.argv = [str(script), *rest[1:]]
        runpy.run_path(str(script), run_name="__main__")
        return 0

    if cmd not in SUBCOMMANDS:
        print(USAGE, file=sys.stderr)
        sys.exit("\nunknown command: %s" % cmd)

    module = SUBCOMMANDS[cmd][0]
    sys.argv = ["run.py %s" % cmd, *rest]
    mod = __import__(module, fromlist=["main"])
    result = mod.main(rest)
    return 0 if result is None else int(result)


def main() -> int:
    _reexec_if_needed()
    if not SCRIPTS.is_dir():
        sys.exit("concordance: scripts/ not found next to run.py (looked in %s)" % HERE)
    sys.path.insert(0, str(SCRIPTS))
    return _dispatch(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
