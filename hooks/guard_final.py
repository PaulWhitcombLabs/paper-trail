#!/usr/bin/env python3
"""PreToolUse guard: keep Write/Edit/MultiEdit out of a paper's final/ and paper.json.

A guard against drift, not security. Any error means allow.
"""
import json
import os
import sys
from pathlib import Path

REASON = ("paper-trail: final/ and paper.json are written only by paper.py. "
          "Change the source files, then run paper.py (approve, advance or finish).")


def is_paper(folder):
    """True when the folder holds a paper-trail paper.json (a damaged one still counts)."""
    state = folder / "paper.json"
    if not state.is_file():
        return False
    try:
        data = json.loads(state.read_text(encoding="utf-8"))
        return not isinstance(data, dict) or ("schema" in data and "stage" in data)
    except ValueError:
        return True


def same(path, other):
    # samefile also catches another spelling on a filesystem that ignores case.
    return path == other or (path.exists() and other.exists() and os.path.samefile(path, other))


def protected(path):
    if same(path, path.parent / "paper.json") and is_paper(path.parent):
        return True
    return any(same(folder, folder.parent / "final") and is_paper(folder.parent) for folder in path.parents)


def main():
    event = json.load(sys.stdin)
    if event.get("tool_name") not in ("Write", "Edit", "MultiEdit"):
        return
    target = os.path.join(event.get("cwd") or os.getcwd(), os.path.expanduser(event["tool_input"]["file_path"]))
    # "a/link/.." means different things read as text and followed on disk, so try both.
    text = os.path.normpath(target)
    candidates = (text, os.path.realpath(text), os.path.realpath(target))
    if any(protected(Path(c)) for c in candidates):
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                 "permissionDecision": "deny",
                                                 "permissionDecisionReason": REASON}}))


if __name__ == "__main__":
    try:
        main()
    except BaseException:
        pass
    sys.exit(0)
