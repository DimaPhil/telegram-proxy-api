"""Mutation-test the safety-critical modules and fail when the kill rate drops below the recorded floor.

The modules and pytest arguments live in pyproject.toml under [tool.mutmut]. Surviving mutants are listed so a drop
can be traced to the test that should have caught it. Known survivors are equivalent mutants: SQL keyword case,
exception message text, and the write-only owner index in the Bot cache. Mark a new line whose mutants are all
equivalent (SQL text, log messages) with `# pragma: no mutate` instead of lowering the floor.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Raise this when tests improve; never lower it to land a change.
MINIMUM_KILL_RATE = 0.84


def main() -> int:
    shutil.rmtree(ROOT / "mutants", ignore_errors=True)  # stale mutants from older code would skew the score
    mutmut = [sys.executable, "-m", "mutmut"]
    subprocess.run([*mutmut, "run"], cwd=ROOT, check=False)
    subprocess.run([*mutmut, "export-cicd-stats"], cwd=ROOT, check=True, capture_output=True)
    stats = json.loads((ROOT / "mutants" / "mutmut-cicd-stats.json").read_text(encoding="utf-8"))
    finished = sum(stats[state] for state in ("killed", "survived", "timeout", "suspicious", "segfault", "skipped"))
    if finished + stats["no_tests"] != stats["total"]:
        # An interrupted run, or a baseline failure inside mutants/ (e.g. a test reads a file mutmut does not copy).
        print(f"mutmut did not finish every mutant: {stats}; see its output above", file=sys.stderr)
        return 1
    tested = stats["total"] - stats["skipped"] - stats["no_tests"]
    caught = stats["killed"] + stats["timeout"]
    rate = caught / tested if tested else 0.0
    subprocess.run([*mutmut, "results"], cwd=ROOT, check=False)
    print(f"mutation kill rate {rate:.1%} ({caught}/{tested}); floor {MINIMUM_KILL_RATE:.0%}")
    if stats["no_tests"] or stats["suspicious"] or stats["segfault"]:
        print(f"unexpected mutant states: {stats}", file=sys.stderr)
        return 1
    return 0 if rate >= MINIMUM_KILL_RATE else 1


if __name__ == "__main__":
    sys.exit(main())
