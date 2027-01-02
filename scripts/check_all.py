"""Run every offline check in parallel: Ruff, the documentation check and the tests.

Usage: python scripts/check_all.py [--force]
A pass is remembered for a day. While no file changes, the next run (the push hook, usually)
reuses it instead of testing the same files twice. ``--force`` runs the checks anyway.
Test files are split into groups of similar size, each in its own pytest process.
Exit 0 = everything passed. Needs no Live connection and no network.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GROUPS = 4
PASS_SECONDS = 24 * 3600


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


def git(*args: str) -> bytes | None:
    try:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None


def fingerprint() -> str | None:
    """Hash of Python and every file git tracks or would add; None outside a git checkout."""
    names = git("ls-files", "-z", "--cached", "--others", "--exclude-standard")
    if names is None:
        return None
    digest = hashlib.sha256(f"{Path(sys.prefix).resolve()} {sys.version}".lower().encode())
    for name in sorted(set(names.split(b"\0")) - {b""}):
        path = ROOT / os.fsdecode(name)
        content = path.read_bytes() if path.is_file() else b"missing"
        content = content.replace(b"\r\n", b"\n")  # git rewrites line endings on checkout
        digest.update(name + b"\0" + hashlib.sha256(content).digest())
    return digest.hexdigest()


def passed_before(record: Path, state: str) -> bool:
    try:
        fresh = time.time() - record.stat().st_mtime < PASS_SECONDS
        return fresh and record.read_text(encoding="utf-8") == state
    except OSError:
        return False


def run(job: tuple[str, list[str]]) -> tuple[str, int, str, float]:
    name, args = job
    began = time.monotonic()
    done = subprocess.run(
        [sys.executable, *args], cwd=ROOT, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
    )  # fmt: skip
    return name, done.returncode, done.stdout.strip(), time.monotonic() - began


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--force", action="store_true", help="ignore a remembered pass")
    force = parser.parse_args().force
    # A git hook exports GIT_DIR and friends, which would redirect git calls made by a test.
    for key in [k for k in os.environ.keys() if k.startswith("GIT_")]:
        os.environ.pop(key)
    os.environ["PYTHONIOENCODING"] = "utf-8"
    state = fingerprint()
    record = None
    if state:
        where = git("rev-parse", "--git-path", "check_all.pass") or b""
        record = ROOT / os.fsdecode(where.strip())
        if not force and passed_before(record, state):
            print("ok   nothing changed since the last pass; --force runs the checks again")
            return 0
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
    if record and not failed and fingerprint() == state:  # an edit mid-run voids the pass
        record.write_text(state, encoding="utf-8")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
