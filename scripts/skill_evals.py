"""Run the tg skill eval suite: does the skill change what an agent does with `tg`, compared with no skill?

`claude plugin eval` needs a plugin root, so this copies the skill from cli/src into evals/tg-skill/skills/ (never a
symlink: plugin loading rejects paths outside the root), renders the real CLI's help and operation catalog for the stub
(the eval sandbox cannot run this virtualenv), puts the stub `tg` with canned data first on PATH, and runs every case
with and without the skill. Runs are paid Claude sessions; nothing reaches Telegram or the deployed API.

Inside an eval run, HOME and the temp directory are read-only, every Bash result is reported as "Exit code 1", and
this virtualenv cannot be executed, so the stub is stateless and reads only the help rendered here. Bash runs need
the Claude Code sandbox; on Ubuntu that means bubblewrap, socat and an AppArmor profile for bwrap. Pass
`--keep-temp` to inspect a run's trace.jsonl; traces are deleted otherwise.
Extra arguments pass through, e.g. `scripts/skill_evals.py --case 'read-only-*' --runs 1`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "evals" / "tg-skill"
SKILL = ROOT / "cli" / "src" / "telegram_proxy_cli" / "skills" / "tg"


def command_words() -> set[tuple[str, ...]]:
    """Every command and command group the real CLI accepts; the stub refuses anything else."""
    from telegram_proxy_cli.catalog import COMMANDS

    commands = {(), ("operations",), ("auth-status",), ("login",), ("logout",), ("skill",)}
    return commands | {command[:1] for command in COMMANDS.values()} | set(COMMANDS.values())


def render_help(real_tg: str) -> dict[str, str]:
    """Help text for every command and group, plus the operation catalog, keyed by the words before --help."""
    from telegram_proxy_cli.catalog import operations

    commands = command_words()
    rendered: dict[str, str] = {}

    def run(*args: str) -> str:
        environment = {"HOME": home, "PATH": os.environ.get("PATH", "")}  # no saved credentials: help only
        result = subprocess.run([real_tg, *args], capture_output=True, text=True, env=environment, check=False)
        return result.stdout + result.stderr

    with tempfile.TemporaryDirectory() as home:
        for command in commands:
            rendered[" ".join(command)] = run(*command, "--help")
        rendered["operations list"] = run("operations", "list")
        for operation in operations():
            rendered[f"operations describe {operation.id}"] = run("operations", "describe", operation.id)
    return rendered


def main() -> int:
    claude = shutil.which("claude")
    real_tg = shutil.which("tg", path=str(Path(sys.executable).parent))
    if claude is None or real_tg is None:
        print("skill evals need the claude CLI on PATH and `make install` (for tg help text)", file=sys.stderr)
        return 2
    target = PLUGIN / "skills" / "tg"
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(SKILL, target)
    (PLUGIN / "stubs" / ".help.json").write_text(json.dumps(render_help(real_tg)), encoding="utf-8")
    # A nested session must not inherit this session's Claude Code or T3 Code state.
    environment = {name: value for name, value in os.environ.items() if not name.startswith(("CLAUDE", "T3"))}
    environment["PATH"] = f"{PLUGIN / 'stubs'}{os.pathsep}{environment.get('PATH', '')}"
    # --trust-plugin: the suite and stub are this repository's own code.
    command = [claude, "plugin", "eval", str(PLUGIN), "--trust-plugin", "--allow-tools", "Bash", "--no-publish"]
    command += sys.argv[1:]
    return subprocess.run(command, cwd=ROOT, env=environment, check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
