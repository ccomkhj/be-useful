#!/usr/bin/env python3
"""A scripted stand-in for a coding agent, used only by `nightshift demo`.

It follows the same contract as a real agent command (--agent-cmd): the prompt
arrives on stdin, the workspace is the current directory, and memory between
sessions lives in the notes file. It fixes one known bug per session.
"""
import os
import sys
import time
from pathlib import Path

FIXES = [
    ("slugify did not lowercase its input",
     '    text = text.strip()\n', '    text = text.strip().lower()\n'),
    ("word_count split on single spaces, so repeated whitespace and empty strings were miscounted",
     '    return len(text.split(" "))\n', '    return len(text.split())\n'),
    ("truncate appended the ellipsis after cutting at the limit, so results were 3 characters too long",
     '    return text[:limit] + "..."\n', '    return text[: max(0, limit - 3)] + "..."\n'),
]


def say(text, pause=1.2):
    print(text, flush=True)
    time.sleep(float(os.environ.get("FAKE_AGENT_PAUSE", pause)))


def main():
    sys.stdin.read()
    mode = os.environ.get("NIGHTSHIFT_MODE", "work")
    notes = Path(os.environ.get("NIGHTSHIFT_NOTES", "notes.md"))
    summary = Path(os.environ.get("NIGHTSHIFT_SUMMARY_FILE", "summary.md"))
    done = notes.read_text().count("FIXED:") if notes.exists() else 0

    if mode == "summary":
        summary.write_text(
            "## Outcome\n\nAll three bugs in `textkit` are fixed and the test suite passes. "
            "The tests themselves were not modified.\n\n"
            "## What changed\n\n" + "\n".join("- %s%s." % (f[0][0].upper(), f[0][1:]) for f in FIXES) + "\n\n"
            "## Verification\n\n`python3 -m unittest discover -s tests -q` exits 0 (7 tests).\n\n"
            "## Open issues\n\nNone.\n\n## Next steps\n\nReview the branch and merge it.\n")
        return

    say("Reading notes: %d of %d known problems fixed so far." % (done, len(FIXES)))
    if done >= len(FIXES):
        say("Nothing left to do.")
        return
    what, old, new = FIXES[done]
    say("  > Bash  python3 -m unittest discover -s tests -q")
    say("Investigating the next failing test group ...")
    target = Path("textkit/__init__.py")
    source = target.read_text()
    say("  > Read  textkit/__init__.py")
    say("Found it: %s." % what)
    target.write_text(source.replace(old, new))
    say("  > Edit  textkit/__init__.py")
    with notes.open("a") as fh:
        fh.write("- FIXED: %s\n" % what)
    remaining = len(FIXES) - done - 1
    summary.write_text("Fixed a bug: %s. %s\n" % (what, "%d known problem(s) left." % remaining if remaining else "All known problems are fixed."))
    say("Updated the notes. Ending the session.")


if __name__ == "__main__":
    main()
