"""Print one version's section of CHANGELOG.md, for the GitHub release body.

    python scripts/release_notes.py 0.2.0

Exits non-zero if CHANGELOG.md has no section for that version, so a release can't go
out without notes.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

CHANGELOG = Path(__file__).resolve().parent.parent / "CHANGELOG.md"


def notes(version: str, text: str) -> str:
    match = re.search(
        rf"^## {re.escape(version)}\b[^\n]*\n(.*?)(?=^## |\Z)", text, flags=re.MULTILINE | re.DOTALL
    )
    if match is None:
        raise LookupError(f"CHANGELOG.md has no section for {version}")
    return match.group(1).strip() + "\n"


if __name__ == "__main__":
    try:
        sys.stdout.write(notes(sys.argv[1].removeprefix("v"), CHANGELOG.read_text()))
    except LookupError as error:
        sys.exit(str(error))
