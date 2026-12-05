import pytest

from scripts.release_notes import CHANGELOG, notes

SAMPLE = """# Changelog

## 0.2.0 (2026-11-25)

New:

- thing one

## 0.1.0 (2026-11-23)

First version.
"""


def test_picks_out_one_section() -> None:
    assert notes("0.2.0", SAMPLE) == "New:\n\n- thing one\n"
    assert notes("0.1.0", SAMPLE) == "First version.\n"


def test_a_missing_version_is_an_error() -> None:
    with pytest.raises(LookupError, match=r"no section for 9\.9\.9"):
        notes("9.9.9", SAMPLE)


def test_the_real_changelog_has_the_current_version() -> None:
    import ratelimit

    assert notes(ratelimit.__version__, CHANGELOG.read_text()).strip()
