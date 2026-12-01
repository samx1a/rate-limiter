"""Docs can't quietly fall behind the code: every setting the app reads must be in
the README's settings table and in .env.example."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SOURCE = (ROOT / "webapp" / "settings.py").read_text()
# read("NAME", ...) and env.get("NAME") / env["NAME"] in Settings.from_env
VARIABLES = sorted(set(re.findall(r'(?:read\(|env\.get\(|env\[)\s*"([A-Z][A-Z0-9_]+)"', SOURCE)))


def test_found_the_settings() -> None:
    assert len(VARIABLES) > 15 and "REDIS_URL" in VARIABLES  # the regex still works


@pytest.mark.parametrize("name", VARIABLES)
def test_setting_is_in_the_readme_table(name: str) -> None:
    table_rows = [
        line for line in (ROOT / "README.md").read_text().splitlines() if line.startswith("|")
    ]
    assert any(f"`{name}`" in row for row in table_rows), f"{name} missing from README settings"


@pytest.mark.parametrize("name", VARIABLES)
def test_setting_is_in_env_example(name: str) -> None:
    example = (ROOT / ".env.example").read_text()
    assert re.search(rf"^#?\s*{name}=", example, re.MULTILINE), f"{name} missing from .env.example"
