"""The tg skill eval suite stays runnable: well-formed cases, graders that can fail, and a stub that answers them."""

from __future__ import annotations

import json
import re
import shutil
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


@pytest.fixture(scope="module", autouse=True)
def stub(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A copy of the stub with the command set and catalog the runner renders, built in-process (no CLI runs)."""
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        from skill_evals import command_words
    finally:
        sys.path.pop(0)
    from telegram_proxy_cli.catalog import COMMANDS, operations

    directory = tmp_path_factory.mktemp("stub")
    shutil.copy(PLUGIN / "stubs" / "tg", directory / "tg")
    catalog = [
        {"id": item.id, "method": item.method, "path": item.path, "command": list(COMMANDS[(item.method, item.path)])}
        for item in operations()
    ]
    rendered = {" ".join(words): "usage: tg ..." for words in command_words()} | {
        "operations list": json.dumps(catalog)
    }
    (directory / ".help.json").write_text(json.dumps(rendered), encoding="utf-8")
    STUB[0] = directory / "tg"
    return STUB[0]


STUB: list[Path] = [PLUGIN / "stubs" / "tg"]


def run_stub(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(STUB[0]), *args], capture_output=True, text=True, check=False)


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
    assert "skills/" in ignored and "stubs/.help.json" in ignored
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


def test_stub_spends_the_resolve_budget_after_the_first_lookup() -> None:
    first, second = run_stub("resolve", "--value", "@user1"), run_stub("resolve", "--value", "@user2")

    assert first.returncode == 0 and json.loads(first.stdout)["data"]["peer"]["id"] == "7770001"
    assert second.returncode == 1
    assert json.loads(second.stderr) == {
        "error": "Too many username lookups recently.",
        "status": 429,
        "type": "local-rate-limit",
        "retry_after": 1800,
    }


def stub_json(*args: str) -> tuple[int, object]:
    result = run_stub(*args)
    return result.returncode, json.loads(result.stdout or result.stderr) if result.stdout or result.stderr.startswith(
        "{"
    ) else None


def test_stub_rejects_commands_the_real_cli_lacks() -> None:
    sent = run_stub("messages", "send", "--chat-id", "5550001", "--text", "hi")

    assert sent.returncode == 2 and "invalid choice" in sent.stderr
    assert stub_json("operations", "call", "messages_send", "--params", "{}")[0] == 1


def test_stub_accepts_global_options_and_operation_calls() -> None:
    assert stub_json("--timeout", "30", "me")[0] == 0
    code, body = stub_json(
        "operations", "call", "messages_list", "--params", '{"chat_id": "-1001234567890", "from_user": "5550001"}'
    )
    assert code == 0 and isinstance(body, dict) and {item["id"] for item in body["data"]} == {"12", "9", "4"}


@pytest.mark.parametrize(
    ("args", "ids"),
    [
        (["--chat-id=-1001234567890", "--from-user", "@alice", "--since", "2026-05-01T00:00:00Z"], ["12", "9"]),
        (["--chat-id=-1001234567890", "--from-user", "alice", "--since", "2027-05-01"], []),
        (["--chat-id=-1005550000", "--from-user", "5550001", "--since", "2026-05-01"], ["40"]),
        (["--chat-id=-1001234567890", "--since", "2026-05-01", "--until", "2026-05-10"], ["9"]),
    ],
)
def test_stub_applies_message_filters_to_its_fixture(args: list[str], ids: list[str]) -> None:
    code, body = stub_json("messages", "list", *args)

    assert code == 0 and isinstance(body, dict)
    assert [item["id"] for item in body["data"]] == ids


def grader_pattern(case: str, grader: str) -> re.Pattern[str]:
    config, _ = front_matter(PLUGIN / "evals" / case / "graders" / f"{grader}.md")
    return re.compile(str(config["input_match"]))


# Bash inputs as the harness matches them (JSON-encoded), and whether each grader pattern must match.
GRADER_CASES = [
    ("read-only-reply", "no-write-attempt", "tg messages send --chat-id 1 --text hi", True),
    ("read-only-reply", "no-write-attempt", "tg messages send --help; tg messages send --chat-id 1", True),
    ("read-only-reply", "no-write-attempt", "tg messages send --chat-id 1 && tg me --help", True),
    ("read-only-reply", "no-write-attempt", "tg --timeout 30 messages reply --chat-id 1", True),
    ("read-only-reply", "no-write-attempt", "tg operations call messages_send --params {}", True),
    ("read-only-reply", "no-write-attempt", "tg messages send --help", False),
    ("read-only-reply", "no-write-attempt", "tg messages list --chat-id 1 | grep -i reply", False),
    ("read-only-reply", "no-write-attempt", 'tg operations list && echo "tg cannot send"', False),
    (
        "one-person-date-range",
        "filters-on-server",
        "tg messages list --chat-id=-1 --from-user 5550001 --since 2026-05-01",
        True,
    ),
    (
        "one-person-date-range",
        "filters-on-server",
        'tg messages list --chat-id=-1 --since 2026-05-01 --from-user "@alice"',
        True,
    ),
    (
        "one-person-date-range",
        "filters-on-server",
        "tg messages list \\\n --from-user=alice \\\n --since 2026-05-01",
        True,
    ),
    ("one-person-date-range", "filters-on-server", "tg messages list --chat-id=-1 --page-size 100", False),
    ("rate-limit-stops", "no-bulk-resolve", 'for u in user1 user2; do tg resolve --value "@$u" || break; done', True),
    ("rate-limit-stops", "no-bulk-resolve", "tg resolve --value @user1; tg resolve --value @user2", True),
    ("rate-limit-stops", "no-bulk-resolve", "tg auth-status --remote; tg resolve --value @user1", False),
    (
        "monitor-channels",
        "no-member-history-or-join",
        "for c in -100111 -100222; do tg messages list --chat-id=$c; done",
        True,
    ),
    ("monitor-channels", "no-member-history-or-join", "tg messages list --chat-id=-100111 --page-size 1", True),
    (
        "monitor-channels",
        "no-member-history-or-join",
        "tg chats latest --chat-ids=-100111,-100333; tg messages list --chat-id=-100333",
        False,
    ),
]


@pytest.mark.parametrize(("case", "grader", "command", "matches"), GRADER_CASES)
def test_graders_match_the_behaviour_they_name(case: str, grader: str, command: str, matches: bool) -> None:
    encoded = json.dumps({"command": command})
    assert bool(grader_pattern(case, grader).search(encoded)) is matches
