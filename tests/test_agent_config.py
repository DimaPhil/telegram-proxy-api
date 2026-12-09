"""Shared coding-agent configuration: generated-file guard, hook wiring and the single instruction file."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / "scripts" / "guard_generated_files.py"
OPENAPI = "cli/src/telegram_proxy_cli/openapi.json"
SECRET_READS = {
    "Read(.env)",
    "Read(.env.e2e)",
    "Read(.envrc)",
    "Read(data/**)",
    "Read(*.session)",
    "Read(*.session-journal)",
}
MARKDOWN_BLOCK = re.compile(r"^( {0,3}[-*+] | {0,3}\d+[.)] |#|\||>|<|```|~~~|    |\t)")


def run_guard(payload: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(GUARD)], input=payload, capture_output=True, text=True, check=False, cwd=ROOT
    )


@pytest.mark.parametrize(
    "event",
    [
        {"tool_name": "Edit", "tool_input": {"file_path": str(ROOT / OPENAPI)}},
        {"tool_name": "Write", "cwd": str(ROOT / "cli"), "tool_input": {"file_path": "../requirements.lock"}},
        {
            "tool_name": "apply_patch",
            "tool_input": {"input": f"*** Begin Patch\n*** Update File: {OPENAPI}\n@@\n-a\n+b\n*** End Patch\n"},
        },
        {
            "tool_name": "apply_patch",
            "tool_input": {"command": "*** Begin Patch\n*** Delete File: requirements.lock\n*** End Patch\n"},
        },
    ],
)
def test_guard_blocks_hand_edits_of_generated_files(event: dict[str, object]) -> None:
    result = run_guard(json.dumps(event))

    assert result.returncode == 2
    assert "is generated; do not hand-edit it" in result.stderr
    assert "Regenerate it with:" in result.stderr


@pytest.mark.parametrize(
    "payload",
    [
        json.dumps({"tool_name": "Edit", "tool_input": {"file_path": str(ROOT / "README.md")}}),
        json.dumps({"tool_name": "Write", "tool_input": {"file_path": "/elsewhere/requirements.lock"}}),
        json.dumps({"tool_name": "apply_patch", "tool_input": {"input": "*** Update File: scripts/check.py\n"}}),
        json.dumps({"tool_input": "not an object"}),
        json.dumps(["not", "an", "event"]),
        "not json",
        "",
    ],
)
def test_guard_allows_other_paths_and_fails_open(payload: str) -> None:
    result = run_guard(payload)

    assert result.returncode == 0
    assert result.stderr == ""


def test_generated_paths_exist() -> None:
    spec = importlib.util.spec_from_file_location("guard_generated_files", GUARD)
    assert spec is not None and spec.loader is not None
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)

    assert guard.GENERATED
    assert all((ROOT / path).is_file() for path in guard.GENERATED)


def test_runtime_hooks_run_the_guard() -> None:
    claude = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    codex = json.loads((ROOT / ".codex" / "hooks.json").read_text(encoding="utf-8"))

    for settings, matcher in ((claude, "Edit|Write|MultiEdit"), (codex, "^apply_patch$")):
        (entry,) = settings["hooks"]["PreToolUse"]
        assert entry["matcher"] == matcher
        (hook,) = entry["hooks"]
        assert hook["type"] == "command"
        assert "scripts/guard_generated_files.py" in hook["command"]


def test_agents_md_is_the_only_instruction_file() -> None:
    # Claude Code skips AGENTS.md whenever one of these exists in the working directory or an ancestor.
    tracked = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", "*CLAUDE.md", "*CLAUDE.local.md"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()

    assert tracked == [], "Put instructions in AGENTS.md; Claude Code skips AGENTS.md when a CLAUDE.md exists."
    assert not any((ROOT / name).exists() for name in ("CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md"))


def test_shared_agent_config_denies_secrets_and_holds_no_personal_settings() -> None:
    claude = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))

    assert set(claude) <= {"$schema", "attribution", "permissions", "hooks"}
    # Shared policy: Claude Code adds no Co-Authored-By trailer or generated-with PR line here.
    assert claude.get("attribution") == {"commit": "", "pr": ""}
    assert set(claude["permissions"]) == {"deny"}, "Personal allow-lists go in .claude/settings.local.json."
    assert set(claude["permissions"]["deny"]) == SECRET_READS, (
        "Shared config only denies secret reads; update SECRET_READS deliberately for a new secret location."
    )
    assert ".claude/settings.local.json" in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()


def test_markdown_paragraphs_are_single_lines() -> None:
    tracked = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", "*.md"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    wrapped = []
    for name in tracked:
        if not (ROOT / name).is_file():
            continue
        lines = (ROOT / name).read_text(encoding="utf-8").splitlines()
        start = lines.index("---", 1) + 1 if lines[:1] == ["---"] else 0
        fenced = False
        for number in range(start, len(lines)):
            line, previous = lines[number], lines[number - 1] if number > start else ""
            if line.lstrip().startswith(("```", "~~~")):
                fenced = not fenced
                continue
            if fenced or not line.strip() or not previous.strip() or MARKDOWN_BLOCK.match(line):
                continue
            if not previous.lstrip().startswith(("```", "~~~")):
                wrapped.append(f"{name}:{number + 1}")

    assert wrapped == [], "Keep each Markdown paragraph on one physical line; join or separate these lines."
