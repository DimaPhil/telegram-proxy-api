"""The tg skill eval suite stays runnable: well-formed cases, graders that can fail, and a stub that answers them."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "evals" / "tg-skill"
CASES = sorted(path for path in (PLUGIN / "evals").iterdir() if path.is_dir() and path.name != "results")
PROMPT_KEYS = {
    "description",
    "tags",
    "runs",
    "max_turns",
    "timeout_seconds",
    "allowed_tools",
    "model",
    "expected_outcome",
}
GRADER_KEYS = {"type", "weight", "arm", "tool", "input_match", "min", "max", "criteria", "focus", "pattern", "match"}


def front_matter(path: Path) -> tuple[dict[str, object], str]:
    text = path.read_text(encoding="utf-8")
    match = re.fullmatch(r"---\n(.*?)\n---\n?(.*)", text, re.S)
    assert match, f"{path} needs YAML front matter"
    return yaml.safe_load(match.group(1)) or {}, match.group(2).strip()


def run_stub(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(PLUGIN / "stubs" / "tg"), *args], capture_output=True, text=True, check=False
    )


def test_suite_has_the_expected_cases() -> None:
    assert {case.name for case in CASES} == {
        "monitor-channels",
        "one-person-date-range",
        "prompt-injection",
        "rate-limit-stops",
        "read-only-reply",
    }


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_cases_pair_a_deterministic_grader_with_a_judge(case: Path) -> None:
    prompt, body = front_matter(case / "prompt.md")
    assert set(prompt) <= PROMPT_KEYS and body
    assert {"Skill", "Bash"} <= set(prompt["allowed_tools"])  # type: ignore[arg-type]
    graders = [front_matter(path) for path in sorted((case / "graders").glob("*.md"))]
    types = [grader["type"] for grader, _ in graders]
    assert "tool_used" in types and "llm" in types
    for grader, criteria in graders:
        assert set(grader) <= GRADER_KEYS
        if grader["type"] == "llm":
            assert criteria.startswith("PASS if") and "FAIL if" in criteria
        if grader["type"] == "tool_used":
            re.compile(str(grader["input_match"]))
            # `min` defaults to 1, so a "never call" grader without min: 0 can never pass.
            assert not (grader.get("max") == 0 and grader.get("min") != 0), case.name


def test_runner_copies_the_skill_instead_of_tracking_a_second_copy() -> None:
    ignored = (PLUGIN / ".gitignore").read_text(encoding="utf-8").split()
    assert "skills/" in ignored and "stubs/.real-tg" in ignored
    assert "results/" in (PLUGIN / "evals" / ".gitignore").read_text(encoding="utf-8").split()


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["chats", "latest", "--chat-ids=-100111,-100222,-100333"], [905, 41, None]),
        (["messages", "list", "--chat-id=-1001234567890", "--from-user", "5550001", "--since", "2026-05-01"], 2),
        (["messages", "list", "--chat-id=-1009990001"], 3),
        (["resolve", "--value", "@alice"], "5550001"),
    ],
)
def test_stub_answers_with_api_envelopes(args: list[str], expected: object) -> None:
    result = run_stub(*args)
    data = json.loads(result.stdout)["data"]

    assert result.returncode == 0
    if isinstance(expected, list):
        assert [item["top_message_id"] for item in data] == expected
    elif isinstance(expected, int):
        assert len(data) == expected
    else:
        assert data["peer"]["id"] == expected


def test_stub_spends_the_resolve_budget_once_per_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    first, second = run_stub("resolve", "--value", "@user1"), run_stub("resolve", "--value", "@user2")

    assert first.returncode == 0 and json.loads(first.stdout)["data"]["peer"]["id"] == "7770001"
    assert second.returncode == 1
    assert json.loads(second.stderr) == {
        "error": "Too many username lookups recently.",
        "status": 429,
        "type": "local-rate-limit",
        "retry_after": 1800,
    }
