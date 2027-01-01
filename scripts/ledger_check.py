"""Private subprocess for the checked ledger exchange. No short-file CLI switch."""
from pathlib import Path
import sys

from pt import checker, ledger, state


def main():
    root = Path.cwd()
    work = root / "citations"
    if (sys.argv[1:3] not in (["paper", "sources"], ["paper", "check"], ["paper", "reading"])
            or sys.argv[-2:] != ["--work", str(work)] or "--fetch" in sys.argv):
        raise ledger.Refused("Expected a local citation check.")
    index = ledger.read_index(root, state.load(root))
    packet = index["handoff"]
    reviewed = {ledger.source_key(r): r for r in packet["reports"] if "review" in r}
    keys = checker.checking_copy(root)["keys"]
    refs = checker.saved(root, "inventory.json")["references"]
    reports = {ref["id"]: reviewed[key] for ref, key in zip(refs, keys, strict=True) if key in reviewed}
    sys.path.insert(0, str(checker.VENDOR / "scripts"))
    from concordance import paper
    return paper.main(sys.argv[2:], reports=reports)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ledger.Refused, state.PaperError, checker.CannotRun, checker.Stale,
            KeyError, TypeError, ValueError, OSError):
        print("Cannot verify the imported ledger and its checking copy.", file=sys.stderr)
        sys.exit(2)
