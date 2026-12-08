"""Agent PreToolUse hook: refuse hand edits to generated files.

Claude Code (Edit/Write) and Codex (apply_patch) pass the pending tool call as JSON on stdin. A recognized
edit of a generated file exits 2 with the regeneration command on stderr, which both runtimes feed back to the
agent. Anything unexpected exits 0: this is a cheap guard, not a security boundary. Generators write files
directly, so regeneration is unaffected. Stdlib only and Python 3.9 compatible, because hooks run under the
system `python3`.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
GENERATED = {
    "cli/src/telegram_proxy_cli/openapi.json": ".venv/bin/python scripts/export_openapi.py",
    "requirements.lock": (
        "uv pip compile pyproject.toml cli/pyproject.toml --extra dev --universal --output-file requirements.lock"
    ),
}
PATCH_TARGET = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.MULTILINE)


def target_paths(event: dict[str, Any]) -> list[str]:
    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict):
        return []
    paths = [value for key in ("file_path", "path") if isinstance(value := tool_input.get(key), str)]
    for key in ("input", "patch", "command"):
        patch = tool_input.get(key)
        if isinstance(patch, str):
            paths.extend(match.strip() for match in PATCH_TARGET.findall(patch))
    return paths


def violation(event: dict[str, Any]) -> str | None:
    cwd = event.get("cwd")
    base = Path(cwd) if isinstance(cwd, str) and cwd else ROOT
    for raw in target_paths(event):
        relative = os.path.relpath(os.path.normpath(base / raw), ROOT)
        if relative in GENERATED:
            return f"{relative} is generated; do not hand-edit it. Regenerate it with: {GENERATED[relative]}"
    return None


def main() -> int:
    try:
        event = json.load(sys.stdin)
        message = violation(event) if isinstance(event, dict) else None
    except Exception:
        return 0
    if message is None:
        return 0
    print(message, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
