"""Docs can't quietly fall behind the code: every setting the app reads must be in
docs/CONFIGURATION.md and in .env.example, and the README's code example must run."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SOURCE = (ROOT / "webapp" / "settings.py").read_text()
# read("NAME", ...), _secret(env, "NAME") and env.get("NAME") / env["NAME"] in from_env
VARIABLES = sorted(
    set(re.findall(r'(?:read\(|_secret\(env,|env\.get\(|env\[)\s*"([A-Z][A-Z0-9_]+)"', SOURCE))
)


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


DOCS = [ROOT / "README.md", ROOT / "CHANGELOG.md", ROOT / "SECURITY.md", *ROOT.glob("docs/*.md")]
# [text](target) links that aren't web addresses or in-page anchors
LINK = re.compile(r"\]\((?!https?://|mailto:|#)([^)#\s]+)")
# `some/file.py` or `tests/test_x.py::test_name` written in docs or docstrings
FILE_MENTION = re.compile(
    # not part of a URL: nothing path-like right before it
    r"(?<![\w./:-])((?:[\w*-]+/)+[\w.*-]+\.(?:py|lua|md|ya?ml|json|toml|html))(?:::(\w+))?"
)


def broken_references(path: Path) -> list[str]:
    text = path.read_text()
    broken = [target for target in LINK.findall(text) if not (path.parent / target).exists()]
    for mention, function in FILE_MENTION.findall(text):
        base = ROOT if (ROOT / mention.split("/")[0]).exists() else path.parent
        matches = list(base.glob(mention))
        if not matches or (function and f"def {function}(" not in matches[0].read_text()):
            broken.append(mention + (f"::{function}" if function else ""))
    return broken


@pytest.mark.parametrize("path", DOCS, ids=lambda p: str(p.relative_to(ROOT)))
def test_links_and_file_mentions_in_the_docs_resolve(path: Path) -> None:
    assert broken_references(path) == []


def test_file_mentions_in_source_docstrings_resolve() -> None:
    sources = [*ROOT.glob("ratelimit/**/*.py"), *ROOT.glob("webapp/*.py")]
    broken = {str(p.relative_to(ROOT)): broken_references(p) for p in sources}
    assert {path: refs for path, refs in broken.items() if refs} == {}


def test_the_reference_check_catches_a_broken_one(tmp_path: Path) -> None:
    doc = tmp_path / "x.md"
    doc.write_text(
        "See [gone](nope.md), `tests/test_nope.py` and "
        "`tests/test_docs.py::test_that_does_not_exist`."
    )
    assert broken_references(doc) == [
        "nope.md",
        "tests/test_nope.py",
        "tests/test_docs.py::test_that_does_not_exist",
    ]
