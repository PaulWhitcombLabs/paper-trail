#!/usr/bin/env python3
"""The one entry point for paper-trail."""
import argparse
import importlib
import importlib.util
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

MODULES = ("state", "argument", "sources", "quotes", "notes", "draft", "render", "uncited", "checker")


def load():
    """Return (modules that imported, {name: why not})."""
    loaded, missing = {}, {}
    for name in MODULES:
        try:
            loaded[name] = importlib.import_module("pt." + name)
        except ModuleNotFoundError as e:
            missing[name] = "not present" if e.name in (None, "pt." + name) else f"needs {e.name}"
        except Exception as e:
            missing[name] = f"broken: {type(e).__name__}: {e}"
    return loaded, missing


def have_pandoc():
    if shutil.which("pandoc"):
        return True
    try:
        import pypandoc
        return bool(pypandoc.get_pandoc_path())
    except Exception:
        return False


def old_pandoc():
    """The version of the pandoc that would be used, if it is older than 2.15 (no --sandbox)."""
    try:
        from pt import draft
        done = subprocess.run([draft.find_pandoc(), "--version"], capture_output=True, text=True, timeout=60)
        version = re.match(r"pandoc\S*\s+(\d+(?:\.\d+)*)", done.stdout)[1]
        return version if tuple(map(int, version.split("."))) < (2, 15) else None
    except Exception:
        return None


def doctor(args):
    missing = [f"module pt.{name}: {why}" for name, why in load()[1].items()]
    if not have_pandoc():
        missing.append("program pandoc (or the pypandoc_binary package)")
    elif version := old_pandoc():
        missing.append(f"a newer pandoc: {version} is installed, 2.15 or later is needed. Install the current one "
                       "(https://pandoc.org/installing.html) and put it first on PATH, ahead of the old one")
    if not shutil.which("pdftotext"):
        missing.append("program pdftotext")
    print("\n".join(["Missing:", *("  " + m for m in missing)]) if missing else "Everything is present.")
    return 1 if missing else 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="paper.py", description="Run a research paper with checks.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor", help="list what is missing").set_defaults(func=doctor)
    for name, module in load()[0].items():
        if hasattr(module, "add_parser"):
            module.add_parser(sub)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as e:
        print(f"Cannot run: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
