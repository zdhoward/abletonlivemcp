"""Run every offline check in parallel: Ruff, the documentation check and the tests.

Usage: python scripts/check_all.py
Test files are split into groups of similar size, each in its own pytest process.
Exit 0 = everything passed. Needs no Live connection and no network.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GROUPS = 4


def test_groups() -> list[list[str]]:
    """Every test file exactly once, largest first into the lightest group."""
    groups: list[list[str]] = [[] for _ in range(GROUPS)]
    weights = [0] * GROUPS
    files = sorted((ROOT / "tests").rglob("test_*.py"), key=lambda p: (-p.stat().st_size, p.name))
    for path in files:
        lightest = weights.index(min(weights))
        groups[lightest].append(str(path.relative_to(ROOT)))
        weights[lightest] += path.stat().st_size
    return [group for group in groups if group]


def run(job: tuple[str, list[str]]) -> tuple[str, int, str, float]:
    name, args = job
    began = time.monotonic()
    done = subprocess.run(
        [sys.executable, *args], cwd=ROOT, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
    )  # fmt: skip
    return name, done.returncode, done.stdout.strip(), time.monotonic() - began


def main() -> int:
    # A git hook exports GIT_DIR and friends, which would redirect git calls made by a test.
    for key in [k for k in os.environ.keys() if k.startswith("GIT_")]:
        os.environ.pop(key)
    os.environ["PYTHONIOENCODING"] = "utf-8"
    jobs = [("ruff", ["-m", "ruff", "check", "."]), ("docs", ["scripts/check_docs.py"])]
    for i, files in enumerate(test_groups(), 1):
        jobs.append((f"tests {i}", ["-m", "pytest", "-q", "-p", "no:cacheprovider", *files]))
    failed = False
    with ThreadPoolExecutor(len(jobs)) as pool:
        for name, code, output, seconds in pool.map(run, jobs):
            failed |= code != 0
            last = output.splitlines()[-1] if output else ""
            print(f"{'ok  ' if code == 0 else 'FAIL'} {name} ({seconds:.1f} s): {last}")
            if code:
                print(output)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
