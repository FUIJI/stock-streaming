"""Every news/AI setting the API reads is documented in .env.example (CLAUDE.md: keep it current)."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PREFIXES = ("LLM_", "NEWS_", "DIGEST_", "OUTLOOK_", "GEMINI_API_KEY")
INTERNAL = {"GEMINI_BASE_URL"}  # test hook, not a setting


def read_by_code() -> set[str]:
    names = set()
    for path in (ROOT / "api" / "src").rglob("*.py"):
        names |= set(re.findall(r'environ\.get\("([A-Z0-9_]+)"', path.read_text()))
    return {n for n in names if n.startswith(PREFIXES)} - INTERNAL


def test_news_settings_are_documented_in_both_env_examples():
    names = read_by_code()
    assert "LLM_MODEL" in names and "DIGEST_TIMES_ET" in names  # the scan works
    for example in (ROOT / ".env.example", ROOT / "deploy" / "env.vm.example"):
        text = example.read_text()
        missing = sorted(n for n in names if not re.search(rf"\b{n}=", text))
        assert not missing, f"{example.name} lacks {missing}"


def test_the_lite_stack_passes_every_news_setting_to_the_api():
    """Otherwise a value set in .env on the VM silently never reaches the container."""
    compose = (ROOT / "docker-compose.prod.yml").read_text()
    missing = sorted(n for n in read_by_code() if f"{n}: ${{{n}" not in compose)
    assert not missing, f"docker-compose.prod.yml does not pass {missing}"


def code_defaults(name: str) -> set[str]:
    found = set()
    for path in (ROOT / "api" / "src").rglob("*.py"):
        found |= set(re.findall(rf'environ\.get\("{name}", "([^"]*)"\)', path.read_text()))
    return found


def test_code_defaults_match_the_lite_stack():
    """The full stack hands .env to the API as is, so an unset setting falls back to the
    code's default: it must be the value measured on the VM (docker-compose.prod.yml)."""
    compose = (ROOT / "docker-compose.prod.yml").read_text()
    wrong = {}
    for n in sorted(read_by_code()):
        match = re.search(rf"{n}: \$\{{{n}:-([^}}]*)\}}", compose)
        assert match, f"docker-compose.prod.yml has no '{n}: ${{{n}:-default}}'"
        assert code_defaults(n), f'no environ.get("{n}", "default") in api/src to compare'
        lite = match.group(1)
        if code_defaults(n) - {lite}:
            wrong[n] = (lite, code_defaults(n))
    assert not wrong, f"code default differs from docker-compose.prod.yml: {wrong}"
