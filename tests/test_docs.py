"""Docs can't quietly fall behind the code: every setting the app reads must be in
docs/CONFIGURATION.md and in .env.example, and the README's code example must run."""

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
def test_setting_is_in_the_configuration_table(name: str) -> None:
    doc = (ROOT / "docs" / "CONFIGURATION.md").read_text()
    table_rows = [line for line in doc.splitlines() if line.startswith("|")]
    assert any(f"`{name}`" in row for row in table_rows), f"{name} missing from CONFIGURATION.md"


@pytest.mark.parametrize("name", VARIABLES)
def test_setting_is_in_env_example(name: str) -> None:
    example = (ROOT / ".env.example").read_text()
    assert re.search(rf"^#?\s*{name}=", example, re.MULTILINE), f"{name} missing from .env.example"


def test_the_library_example_in_the_readme_runs_and_prints_what_it_says(
    capsys: pytest.CaptureFixture[str],
) -> None:
    readme = (ROOT / "README.md").read_text()
    section = readme.split("## Using it as a library", 1)[1].split("\n## ", 1)[0]
    (code,) = re.findall(r"```python\n(.*?)```", section, flags=re.DOTALL)
    exec(compile(code, "README.md", "exec"), {})  # noqa: S102 - our own README, on purpose
    printed = capsys.readouterr().out.splitlines()
    # Each print has its exact output in a comment, optionally followed by " (why)".
    expected = [
        line.split("  # ", 1)[1].split(" (", 1)[0]
        for line in code.splitlines()
        if line.startswith("print(")
    ]
    assert len(printed) == len(expected) == 4
    for got, want in zip(printed, expected, strict=True):
        assert got == want, (got, want)


def test_the_package_exports_what_the_readme_uses() -> None:
    import ratelimit

    for name in ("TokenBucket", "FakeClock", "LimitSpec", "build_limiter", "RateLimitService"):
        assert name in ratelimit.__all__
