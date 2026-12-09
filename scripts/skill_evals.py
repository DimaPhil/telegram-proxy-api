"""Run the tg skill eval suite: does the skill change what an agent does with `tg`, compared with no skill?

`claude plugin eval` needs a plugin root, so this copies the skill from cli/src into evals/tg-skill/skills/ (never a
symlink: plugin loading rejects paths outside the root), puts a stub `tg` with canned data first on PATH, and runs
every case with and without the skill. Runs are paid Claude sessions; nothing reaches Telegram or the deployed API.
Extra arguments pass through, e.g. `scripts/skill_evals.py --case 'read-only-*' --runs 1`.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "evals" / "tg-skill"
SKILL = ROOT / "cli" / "src" / "telegram_proxy_cli" / "skills" / "tg"


def main() -> int:
    claude = shutil.which("claude")
    real_tg = shutil.which("tg", path=str(Path(sys.executable).parent))
    if claude is None or real_tg is None:
        print("skill evals need the claude CLI on PATH and `make install` (for tg help text)", file=sys.stderr)
        return 2
    target = PLUGIN / "skills" / "tg"
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(SKILL, target)
    (PLUGIN / "stubs" / ".real-tg").write_text(real_tg + "\n", encoding="utf-8")
    # A nested session must not inherit this session's Claude or T3 state (see the eval isolation note in AGENTS.md).
    environment = {name: value for name, value in os.environ.items() if not name.startswith(("CLAUDE", "T3"))}
    environment["PATH"] = f"{PLUGIN / 'stubs'}{os.pathsep}{environment.get('PATH', '')}"
    # --trust-plugin: the suite and stub are this repository's own code.
    command = [claude, "plugin", "eval", str(PLUGIN), "--trust-plugin", "--allow-tools", "Bash", "--no-publish"]
    command += sys.argv[1:]
    return subprocess.run(command, cwd=ROOT, env=environment, check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
