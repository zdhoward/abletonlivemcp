"""The complete Live scenario proof (contract: scripts/proof_contract.py).

One long-lived stdio MCP client with every toolset enabled runs every scenario in
``scripts/final_cases/*.json`` in the nine fixed phases (``proof_contract.PHASES``). Batches add
scenarios to their own case file and never edit this runner.

Scenario file: a JSON list of objects::

    {
      "id": "clips-create-midi",          # unique across every file
      "phase": "musical_edits",           # one of PHASES
      "tools": ["live_create_clips"],     # tools this scenario covers (steps add theirs)
      "needs": ["fixture-tracks"],        # ids that must have passed first (else: blocked)
      "steps": [
        {"tool": "live_create_clips", "args": {...}, "expect": "ok", "save": "clip",
         "confirm": "accept", "assert": [{"path": "status", "equals": "complete"}]}
      ],
      "hook": "clips.check_loop"          # optional: async def check_loop(run, case, chk) in
    }                                     #   scripts/final_cases/clips.py

``expect``: ``ok`` (default), ``refused`` (any code), ``refused:<code>``, or ``ok_or_unsupported``
(success, or ``refused:unsupported`` recorded as a supported refusal). ``args`` strings of the
form ``${key.path}`` are replaced with values saved earlier (``save``) in this run; a value of
``${ledger:<label>}`` is the scratch name recorded under that label. ``confirm`` answers the next
destructive confirmation: ``accept`` | ``decline`` | ``cancel`` (default ``decline``).

Scratch ownership: every object a scenario creates is named ``ALMCP-FINAL <run> <label>`` and is
recorded in the ledger (``run.own(label, kind)``; a step's ``"own": {"label", "kind"}`` does it
declaratively). The elicitation callback accepts a confirmation only when the step asked for
``accept`` AND every target in the confirmation message carries an ``expect_name`` that is
ledger-owned; anything else (an unnamed target included) is declined, so the proof can never
delete the owner's material. Destructive steps therefore always pass ``expect_name``. Two forms
name no target: a clip revert lists the clips read from Live, which must all be ledger-owned, and
the confirmation test changes nothing.

Opt-in: a scenario with ``"opt_in": "seed_group"`` runs only with ``--seed-group NAME``: a group
made by hand in a disposable Set (one empty child track), because Live gives scripts no way to
make the first group. Without the option those scenarios are listed as not run.

Isolation: the server started here has the Max tap off (no section capture can start) and Vital
presets confined to a private temporary folder, deleted afterwards.

Coverage: every tool the server registers must be named by at least one scenario; a gap fails the
run (``--check`` verifies coverage and the manifest offline, without Live).

Exit codes: 0 every scenario passed and coverage is complete; 1 a scenario failed, was blocked,
or a tool has no scenario; 2 the proof could not run (Live/bridge unreachable, read-only, bad
manifest or arguments). ``--only ID[,ID]`` reruns those scenarios and the ones they need.

Provenance: every result row records the build it ran on (git revision and dirty flag, the
Remote Script version/build Live reported, Live's version, which ``ABLETONLIVEMCP_*`` roots
were set) and a hash of its scenario definition (JSON plus hook file). Evidence:
``docs/release/v2-fast-track.{md,json}`` and ``-ledger.json`` hold only a full run;
``--only`` writes ``v2-fast-track-reruns.*`` instead and merges a previous rerun row only when
its build and scenario hash equal this run's on a clean tree (others are dropped, and listed).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path

import mcp_types as types
from live_harness import (
    REPO,
    Abort,
    Checks,
    Harness,
    Refused,
    Stop,
    _flatten,
    _Tee,
    base_parser,
    log_modules,
    server_params,
)
from mcp import ClientSession
from mcp.client.stdio import stdio_client
from proof_contract import PHASES

from abletonlivemcp.bridge import BridgeError
from abletonlivemcp.config import config_path

CASES_DIR = Path(__file__).resolve().parent / "final_cases"
EVIDENCE_MD = REPO / "docs" / "release" / "v2-fast-track.md"
EVIDENCE_JSON = REPO / "docs" / "release" / "v2-fast-track.json"
LEDGER_JSON = REPO / "docs" / "release" / "v2-fast-track-ledger.json"
RERUN_MD = REPO / "docs" / "release" / "v2-fast-track-reruns.md"
RERUN_JSON = REPO / "docs" / "release" / "v2-fast-track-reruns.json"
RERUN_LEDGER = REPO / "docs" / "release" / "v2-fast-track-reruns-ledger.json"
ENV_KEYS = (
    "ABLETONLIVEMCP_FILE_ROOTS", "ABLETONLIVEMCP_ALS_ROOTS", "ABLETONLIVEMCP_DATA_DIR",
    "ABLETONLIVEMCP_KNOWLEDGE", "ABLETONLIVEMCP_TOOLSETS",
)  # fmt: skip
BUILD_KEYS = ("git", "dirty", "script_version", "script_build", "live_version", "env")
SCRATCH_PREFIX = "ALMCP-FINAL"
OPT_INS = ("seed_group",)  # a scenario's "opt_in" value -> the option of the same name
EXPECTS = re.compile(r"^(ok|refused|refused:[A-Za-z_]+|ok_or_unsupported)$")
TEMPLATE = re.compile(r"\$\{([^}]+)\}")
REVERT = "(live_revert_arrangement_clips)."  # ends the first line of a revert's question
REVERT_LINE = re.compile(r"- arrangement clip ('[^']*') at beats \S+ on track \d+ \(\d+ notes\)")
RETURN_PREFIX = re.compile(r"^[A-Z]{1,2}-")


class ManifestError(ValueError):
    """A malformed scenario file: the proof cannot run (exit 2)."""


# ---- manifest -----------------------------------------------------------------------------


def load_cases(directory: Path = CASES_DIR) -> list[dict]:
    """Every scenario, validated and ordered by phase (file order inside a phase)."""
    cases, seen = [], set()
    for path in sorted(directory.glob("*.json")):
        try:
            items = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ManifestError(f"{path.name}: not JSON ({exc})") from None
        if not isinstance(items, list):
            raise ManifestError(f"{path.name}: must be a JSON list of scenarios")
        for n, case in enumerate(items):
            where = f"{path.name}[{n}]"
            if not isinstance(case, dict) or not isinstance(case.get("id"), str):
                raise ManifestError(f"{where}: a scenario is an object with a string 'id'")
            if case["id"] in seen:
                raise ManifestError(f"{where}: duplicate id {case['id']!r}")
            if case.get("phase") not in PHASES:
                raise ManifestError(f"{where}: phase must be one of {PHASES}")
            if case.get("opt_in", OPT_INS[0]) not in OPT_INS:
                raise ManifestError(f"{where}: opt_in must be one of {OPT_INS}")
            for step in case.get("steps", []):
                if not isinstance(step, dict) or not isinstance(step.get("tool"), str):
                    raise ManifestError(f"{where}: every step names a 'tool'")
                if not EXPECTS.match(step.get("expect", "ok")):
                    raise ManifestError(f"{where}: bad expect {step.get('expect')!r}")
                if step.get("confirm", "decline") not in ("accept", "decline", "cancel"):
                    raise ManifestError(f"{where}: confirm is accept|decline|cancel")
            seen.add(case["id"])
            cases.append({**case, "_file": path.stem})
    for case in cases:
        missing = [d for d in case.get("needs", []) if d not in seen]
        if missing:
            raise ManifestError(f"{case['id']}: needs unknown scenario(s) {missing}")
    return sorted(cases, key=lambda c: PHASES.index(c["phase"]))


def covered_tools(cases: list[dict]) -> set[str]:
    out: set[str] = set()
    for case in cases:
        out.update(case.get("tools", []))
        out.update(step["tool"] for step in case.get("steps", []))
    return out


def registered_tools() -> list[str]:
    """Every tool the server registers in any toolset (offline; no Live)."""
    from abletonlivemcp import server

    return sorted(server.SPECS)


# ---- run state ----------------------------------------------------------------------------


@dataclass
class Run:
    """What a scenario sees: the MCP harness, saved values, and the scratch ledger."""

    h: Harness
    run_id: str
    saved: dict = field(default_factory=dict)
    ledger: dict = field(default_factory=dict)  # label -> {name, kind, scenario}
    confirm: str = "decline"
    tool: str = ""  # the tool of the running step
    confirmations: list = field(default_factory=list)
    case_id: str = ""
    unsupported: set = field(default_factory=set)  # save names whose step was refused unsupported

    def own(self, label: str, kind: str) -> str:
        """Record a scratch object this proof creates; returns the name to give it."""
        name = f"{SCRATCH_PREFIX} {self.run_id} {label}"
        self.ledger[label] = {"name": name, "kind": kind, "scenario": self.case_id}
        return name

    def owned_names(self) -> set[str]:
        return {entry["name"] for entry in self.ledger.values()}

    def resolve(self, value):
        """Substitute ``${key.path}`` / ``${ledger:label}`` in step arguments."""
        if isinstance(value, dict):
            return {k: self.resolve(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.resolve(v) for v in value]
        if not isinstance(value, str):
            return value
        whole = TEMPLATE.fullmatch(value)
        if whole:
            return self._lookup(whole.group(1))
        return TEMPLATE.sub(lambda m: str(self._lookup(m.group(1))), value)

    def _lookup(self, key: str):
        if key.startswith("ledger:"):
            label = key.removeprefix("ledger:")
            if label not in self.ledger:
                raise Stop(f"no scratch object labelled {label!r}")
            return self.ledger[label]["name"]
        try:
            return _path(self.saved, key)
        except (KeyError, IndexError, TypeError, ValueError):
            raise Stop(f"saved value {key!r} not found") from None

    async def settle(self, record: dict, timeout: float = 45.0) -> dict:
        """Read a started operation until it is no longer pending. An ``unknown`` record is
        returned, not raised: the hook must explain it or raise Abort."""
        deadline = time.monotonic() + timeout
        while record["state"] == "pending":
            if time.monotonic() >= deadline:
                raise Abort(f"{self.case_id}: operation still pending; stopping all writes")
            await asyncio.sleep(0.5)
            record = await self.h.tool("live_get_operation", {"operation": record["operation"]})
        return record

    async def elicit(self, _ctx, params):
        """Deterministic confirmation: accept only what the step asked for, on owned names."""
        message = getattr(params, "message", "") or ""
        # server.confirmation_message prints one "expect_name=<repr>" per target: every target
        # must carry a ledger-owned name, so an unnamed or foreign target is never accepted.
        names = re.findall(r"expect_name=(None|'[^']*'|\"[^\"]*\")", message)
        lines = message.split("\n")
        if lines[0].endswith(REVERT):  # its targets are the "- " lines read from Live
            found = [REVERT_LINE.fullmatch(line) for line in lines if line.startswith("- ")]
            names = [m.group(1) if m else "None" for m in found]
        owned = self.owned_names()

        def is_owned(quoted: str) -> bool:
            # Live names a return track "<letter>-<name>" (e.g. "G-ALMCP-FINAL ..."): the
            # letter prefix Live adds is not part of the scratch name the ledger recorded.
            name = quoted[1:-1]
            return name in owned or RETURN_PREFIX.sub("", name, count=1) in owned

        action = self.confirm
        if action == "accept" and self.tool != "live_check_confirmation" and (
            not names or any(n == "None" or not is_owned(n) for n in names)
        ):
            action = "decline"
        self.confirmations.append(
            {"scenario": self.case_id, "asked": message[:400], "answer": action}
        )
        self.confirm = "decline"  # one answer per step
        if action == "accept":
            return types.ElicitResult(action="accept", content={"confirm": True})
        return types.ElicitResult(action=action)


def _path(data, dotted: str):
    """Walk ``a.0.b``; a dict key may itself contain dots (``song.count_in``), so the longest
    key that matches the next parts wins. Raises KeyError/IndexError/ValueError when missing."""
    parts = dotted.split(".") if dotted else []
    i = 0
    while i < len(parts):
        if isinstance(data, list):
            data, i = data[int(parts[i])], i + 1
            continue
        if not isinstance(data, dict):
            raise TypeError(f"{'.'.join(parts[:i])} is not a container")
        for j in range(len(parts), i, -1):
            key = ".".join(parts[i:j])
            if key in data:
                data, i = data[key], j
                break
        else:
            raise KeyError(parts[i])
    return data


def _check_asserts(chk: Checks, label: str, result, asserts: list[dict]) -> None:
    for a in asserts:
        try:
            got = _path(result, a.get("path", ""))
        except (KeyError, IndexError, TypeError, ValueError):
            chk.require(False, f"{label} {a.get('path')}", "missing in the result")
            continue
        if "equals" in a:
            chk.require(got == a["equals"], f"{label} {a['path']} == {a['equals']!r}", repr(got))
        if "contains" in a:
            chk.require(a["contains"] in got, f"{label} {a['path']} contains {a['contains']!r}")
        if "approx" in a:
            tol = a.get("tol", 1e-6)
            ok = isinstance(got, int | float) and abs(got - a["approx"]) <= tol
            chk.require(ok, f"{label} {a['path']} ~= {a['approx']} (tol {tol})", repr(got))


LEASE_WAIT = 70.0  # the bridge lease lives at most 60 s (a chain/drum build by another client)


async def _call_waiting_for_lease(run: Run, tool: str, args: dict):
    """One tool call; ``refused:lease_held`` (nothing applied: another client is mid-build)
    is retried until the lease can have expired, then raised like any refusal."""
    deadline = time.monotonic() + LEASE_WAIT
    while True:
        try:
            return await asyncio.wait_for(run.h.tool(tool, args), timeout=45)
        except Refused as exc:
            if exc.code != "lease_held" or time.monotonic() >= deadline:
                raise
            print(f"info {tool}: lease held by another client; retrying")
            await asyncio.sleep(3)


async def run_step(run: Run, chk: Checks, case: dict, n: int, step: dict) -> str:
    """One step; returns ``ok`` or ``unsupported`` (a supported refusal). Raises Stop on a
    required failure."""
    label = f"{case['id']}#{n} {step['tool']}"
    if "own" in step:
        run.own(step["own"]["label"], step["own"].get("kind", "object"))
    run.tool, run.confirm = step["tool"], step.get("confirm", "decline")
    try:
        args = run.resolve(step.get("args", {}))
    except Stop:
        # A step fed by an earlier supported refusal (nothing saved) is skipped, not failed.
        used = {m.split(".")[0] for m in TEMPLATE.findall(json.dumps(step.get("args", {})))}
        if used & run.unsupported:
            chk.info(label, "skipped: its input came from a supported refusal")
            return "unsupported"
        raise
    expect = step.get("expect", "ok")
    try:
        result = await _call_waiting_for_lease(run, step["tool"], args)
    except Refused as exc:
        if exc.code in ("Timeout", "FrameTimeout", "Unreachable", "ReplyTooLarge") or (
            "may have been applied" in str(exc) or "outcome unknown" in str(exc)
        ):
            raise Abort(f"{label}: outcome unknown; stopping all writes: {exc}") from None
        transient = exc.code in ("lease_held", "lease_expired")  # never the refusal under test
        if (expect == "refused" and not transient) or expect == f"refused:{exc.code}":
            if step.get("expect_message"):
                chk.require(step["expect_message"] in str(exc), label,
                            f"expected error text {step['expect_message']!r}: {exc}", fatal=True)
            chk.require(True, label, f"refused {exc.code} as expected")
            return "ok"
        if expect == "ok_or_unsupported" and exc.code == "unsupported":
            chk.info(label, f"supported refusal: {exc}")
            if step.get("save"):
                run.unsupported.add(step["save"])
            return "unsupported"
        chk.require(False, label, f"unexpected refusal {exc}", fatal=True)
    if isinstance(result, dict) and (
        result.get("state") == "unknown" or result.get("status") == "unknown"
        or result.get("unknown")
    ):
        raise Abort(f"{label}: unknown operation outcome; stopping all writes")
    if expect.startswith("refused"):
        chk.require(False, label, f"expected {expect} but the call succeeded", fatal=True)
    chk.require(True, label)
    if step.get("save"):
        run.saved[step["save"]] = result
    _check_asserts(chk, label, result, step.get("assert", []))
    return "ok"


def _load_hook(spec: str):
    stem, _, func = spec.partition(".")
    path = CASES_DIR / f"{stem}.py"
    module_spec = importlib.util.spec_from_file_location(f"final_cases_{stem}", path)
    if module_spec is None or not path.is_file():
        raise ManifestError(f"hook file {path.name} not found")
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    return getattr(module, func)


async def run_case(run: Run, case: dict) -> dict:
    """One scenario -> its result row (status pass/fail/unsupported, failures, duration)."""
    chk, start, status = Checks(), time.monotonic(), "pass"
    run.case_id = case["id"]
    print(f"\n== {case['id']} ({case['phase']})")
    try:
        for n, step in enumerate(case.get("steps", [])):
            if await run_step(run, chk, case, n, step) == "unsupported":
                status = "unsupported"
        if case.get("hook"):
            await _load_hook(case["hook"])(run, case, chk)
    except Stop as exc:
        if exc.args:  # a fatal require already recorded its failure; a bare message did not
            chk.require(False, case["id"], str(exc.args[0]))
    except Refused as exc:
        chk.require(False, case["id"], f"unexpected refusal {exc}")
    except TimeoutError:
        raise Abort(f"{case['id']}: tool timed out; outcome unknown, stopping all writes") from None
    except BridgeError as exc:
        if exc.may_have_applied or exc.kind in ("Unreachable", "ConfigError"):
            raise Abort(f"bridge unusable: {exc}") from None
        chk.require(False, case["id"], f"bridge error {exc}")
    if chk.failures:
        status = "fail"
    return {
        "id": case["id"],
        "phase": case["phase"],
        "status": status,
        "checks": chk.passed,
        "failures": chk.failures,
        "seconds": round(time.monotonic() - start, 2),
    }


async def run_all(cases: list[dict], args, state: dict) -> list[dict]:
    with tempfile.TemporaryDirectory(prefix="almcp-final-vital-") as vital_root:
        return await _run_all(cases, args, state, vital_root)


async def _run_all(cases: list[dict], args, state: dict, vital_root: str) -> list[dict]:
    run_id = time.strftime("%m%d-%H%M%S")
    results: list[dict] = []
    done: dict[str, str] = {}  # --only selects every needed scenario, so nothing is assumed
    holder: dict = {}

    async def elicit(ctx, params):
        return await holder["run"].elicit(ctx, params)

    # Audio analysis reads only the scratch folder here; no input device and no Max tap, so
    # nothing is captured. Personal Vital folders are replaced by the private one.
    isolated = {
        "ABLETONLIVEMCP_MAX_TAP": "0", "ABLETONLIVEMCP_VITAL_ROOTS": vital_root,
        "ABLETONLIVEMCP_AUDIO_ROOTS": tempfile.gettempdir(), "ABLETONLIVEMCP_AUDIO_INPUT": "",
        "ABLETONLIVEMCP_SERUM_ROOTS": "",
    }  # fmt: skip
    params = server_params(toolsets="all,experimental", extra_env=isolated)
    async with (
        stdio_client(params) as (r, w),
        ClientSession(r, w, elicitation_callback=elicit) as session,
    ):
        await session.initialize()
        h = Harness(session, args.port, args.timeout)
        h.tool_names = [t.name for t in (await session.list_tools()).tools]
        run = holder["run"] = Run(h=h, run_id=run_id)
        # Store live containers immediately: aborts must retain ownership and completed checks.
        state["ledger"], state["confirmations"], state["results"] = (
            run.ledger, run.confirmations, results
        )
        run.saved["scratch_dir"] = tempfile.gettempdir().replace("\\", "/")
        run.saved["vital_root"], run.saved["seed_group"] = vital_root, args.seed_group
        state["listed"] = h.tool_names
        hello = await h.tool("live_hello")
        version = hello.get("live_version")
        state["live_version"] = (
            ".".join(map(str, version)) if isinstance(version, list | tuple) else version
        )
        state["build"] = build = build_identity(hello, state["live_version"])
        print(f"info build {json.dumps(build, sort_keys=True)}")
        print(f"info live {state['live_version']}; {len(h.tool_names)} tools listed")
        for phase in PHASES:
            phase_cases = [c for c in cases if c["phase"] == phase]
            if phase_cases:
                print(f"\n### phase {PHASES.index(phase) + 1}/9: {phase}")
            for case in phase_cases:
                blocked = [d for d in case.get("needs", []) if done.get(d) not in ("pass",)]
                if blocked:
                    row = {"id": case["id"], "phase": phase, "status": "blocked",
                           "checks": 0, "failures": [f"needs {blocked}"], "seconds": 0}  # fmt: skip
                    print(f"\n== {case['id']}: BLOCKED (needs {blocked})")
                else:
                    row = await run_case(run, case)
                row["provenance"] = {**build, "case": case_hash(case)}
                done[case["id"]] = "pass" if row["status"] in ("pass", "unsupported") else "fail"
                results.append(row)
        state["ledger"] = run.ledger
        state["confirmations"] = run.confirmations
    return results


# ---- evidence -----------------------------------------------------------------------------


def _git(*args: str) -> str:
    try:
        out = subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def build_identity(hello: dict, live_version) -> dict:
    """What a result is bound to: this checkout, the Remote Script Live runs, Live, the env."""
    script = hello.get("script") if isinstance(hello.get("script"), dict) else {}
    return {
        "git": _git("rev-parse", "HEAD") or "unknown",
        "dirty": bool(_git("status", "--porcelain", "--untracked-files=no")),
        "script_version": script.get("version"),
        "script_build": script.get("build"),
        "script_match": script.get("match"),
        "live_version": live_version,
        "env": {key: bool(os.environ.get(key)) for key in ENV_KEYS},
    }


def case_hash(case: dict) -> str:
    """The scenario definition: its JSON (without the loader's file tag) and its hook file."""
    body = {k: v for k, v in case.items() if k != "_file"}
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode())
    if case.get("hook"):
        hook = CASES_DIR / f"{case['hook'].partition('.')[0]}.py"
        digest.update(hook.read_bytes() if hook.is_file() else b"missing")
    return "sha256:" + digest.hexdigest()[:16]


def compatible(row: dict, build: dict | None, hashes: dict[str, str]) -> bool:
    """A previous rerun row may stand next to this run's only on the same clean build and the
    same scenario definition."""
    mark = row.get("provenance")
    if not isinstance(mark, dict) or not build or build["dirty"] or mark.get("dirty"):
        return False
    same_build = all(mark.get(k) == build.get(k) for k in BUILD_KEYS)
    return same_build and mark.get("case") == hashes.get(row.get("id"))


def _merge(prior: list[dict], fresh: list[dict], build=None, hashes=None) -> list[dict]:
    kept = [r for r in prior if compatible(r, build, hashes or {})]
    dropped = sorted({r.get("id") for r in prior} - {r["id"] for r in kept + fresh})
    if dropped:
        print(f"info not merged (other build or scenario definition): {', '.join(dropped)}")
    by_id = {r["id"]: r for r in kept}
    by_id.update({r["id"]: r for r in fresh})
    return sorted(by_id.values(), key=lambda r: (PHASES.index(r["phase"]), r["id"]))


def evidence_paths(subset: bool) -> tuple[Path, Path, Path]:
    """(md, json, ledger): a full run's files, or the separate rerun files for --only."""
    if subset:
        return RERUN_MD, RERUN_JSON, RERUN_LEDGER
    return EVIDENCE_MD, EVIDENCE_JSON, LEDGER_JSON


def write_evidence(results, coverage_gaps, state, code, output, subset=False) -> None:
    md, data, ledger = evidence_paths(subset)
    md.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "date": time.strftime("%Y-%m-%d %H:%M"),
        "run": "subset" if subset else "full",
        "live_version": state.get("live_version"),
        "build": state.get("build"),
        "exit": code,
        "coverage_gaps": coverage_gaps,
        "results": results,
    }
    data.write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8")
    ledger.write_text(
        json.dumps(
            {"ledger": state.get("ledger", {}), "confirmations": state.get("confirmations", [])},
            indent=1,
        )
        + "\n",
        encoding="utf-8",
    )
    log_path, modules = log_modules()
    rows = [
        f"| {r['id']} | {r['phase']} | {r['status']} | {r['checks']} | "
        f"{'; '.join(r['failures'])[:160].replace('|', '/')} |"
        for r in results
    ]
    body = [
        f"# v2 fast-track {'rerun (subset)' if subset else 'final proof'} ({payload['date']})",
        "",
        f"- Live version: {state.get('live_version') or 'unknown'}",
        f"- Build: {json.dumps(state.get('build'), sort_keys=True)}",
        f"- Result: exit {code}",
        f"- Coverage gaps: {', '.join(coverage_gaps) or 'none'}",
        f"- Log.txt: {log_path}",
        f"- Ledger: {ledger.relative_to(REPO).as_posix()}",
        "",
        "| Scenario | Phase | Status | Checks | Failures |",
        "|---|---|---|---:|---|",
        *rows,
        "",
        "## Log.txt (AbletonLiveMCP lines)",
        "",
        "```",
        *(modules or ["(none obtained)"]),
        "```",
        "",
        "## Output",
        "",
        "```",
        output.rstrip(),
        "```",
        "",
    ]
    md.write_text("\n".join(body), encoding="utf-8")


# ---- entry --------------------------------------------------------------------------------


def _select(cases: list[dict], only: str | None) -> list[dict]:
    if not only:
        return cases
    wanted = {x.strip() for x in only.split(",") if x.strip()}
    unknown = wanted - {c["id"] for c in cases}
    if unknown:
        raise ManifestError(f"--only names unknown scenario(s) {sorted(unknown)}")
    # Saved values and the scratch ledger live only in this run, so every scenario a selected
    # one needs (transitively: fixtures included) runs again too.
    by_id = {c["id"]: c for c in cases}
    todo = list(wanted)
    while todo:
        for dep in by_id[todo.pop()].get("needs", []):
            if dep not in wanted:
                wanted.add(dep)
                todo.append(dep)
    return [c for c in cases if c["id"] in wanted]


def _split_opt_in(cases: list[dict], args) -> tuple[list[dict], list[str]]:
    """(scenarios to run, ids left out because their option was not given)."""
    skipped = [c["id"] for c in cases if c.get("opt_in") and not getattr(args, c["opt_in"])]
    if skipped and args.only:
        raise ManifestError(f"{skipped} need --seed-group NAME")
    return [c for c in cases if c["id"] not in skipped], skipped


def _prior() -> list[dict]:
    """Rows of the previous subset rerun (never the full-run file)."""
    try:
        return json.loads(RERUN_JSON.read_text(encoding="utf-8")).get("results", [])
    except (OSError, ValueError):
        return []


def execute(args, state: dict) -> int:
    try:
        cases = load_cases()
        selected, skipped = _select(cases, args.only), []
        if not args.check:
            selected, skipped = _split_opt_in(selected, args)
    except ManifestError as exc:
        print(f"RESULT: ABORT (exit 2): bad scenario manifest: {exc}")
        return 2
    gaps = sorted(set(registered_tools()) - covered_tools(cases))
    print(f"info {len(cases)} scenarios; {len(gaps)} registered tool(s) without a scenario")
    for name in gaps:
        print(f"FAIL coverage: {name} has no scenario")
    if args.check:
        code = 1 if gaps else 0
        print(f"RESULT: {'FAIL' if code else 'PASS'} (exit {code}): offline manifest check")
        return code
    if skipped:
        print(f"info not run (needs --seed-group NAME): {', '.join(skipped)}")
    prior = _prior() if args.only else []
    hashes = {c["id"]: case_hash(c) for c in cases}
    state["gaps"] = gaps
    try:
        try:
            fresh = asyncio.run(run_all(selected, args, state))
        except BaseException as exc:
            raise _flatten(exc) from None
    except Abort as exc:
        print(f"RESULT: ABORT (exit 2): {exc}")
        if "results" in state:
            state["results"] = _merge(prior, state["results"], state.get("build"), hashes)
        return 2
    except BridgeError as exc:
        print(f"RESULT: ABORT (exit 2): bridge unusable: {exc}")
        return 2
    except (OSError, RuntimeError) as exc:
        print(f"RESULT: ABORT (exit 2): could not run the stdio server: {exc!r}")
        return 2
    results = _merge(prior, fresh, state.get("build"), hashes)
    state["results"], state["gaps"] = results, gaps
    unlisted = sorted(set(registered_tools()) - set(state.get("listed", [])))
    for name in unlisted:
        print(f"FAIL listing: {name} is registered but the 'all' server did not list it")
    bad = [r for r in results if r["status"] in ("fail", "blocked")]
    code = 1 if bad or gaps or unlisted else 0
    summary = f"{len(results)} scenarios, {len(bad)} failed/blocked, {len(gaps)} coverage gaps"
    print(f"RESULT: {'FAIL' if code else 'PASS'} (exit {code}): {summary}")
    return code


@contextmanager
def scratch_policy(enabled):
    """Enable authorized disposable proof writes, always leave safe defaults afterward."""
    if not enabled:
        yield
        return
    path = config_path()
    original = path.read_bytes()  # restored byte for byte, whatever happens
    config = json.loads(original)
    config["read_only"] = False
    config.pop("dev_probes", None)
    try:
        path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        yield
    finally:
        path.write_bytes(original)


def main(argv=None) -> int:
    p: argparse.ArgumentParser = base_parser(__doc__.split("\n\n")[0])
    p.add_argument("--only", help="comma-separated scenario ids to rerun (separate evidence)")
    p.add_argument("--seed-group", metavar="NAME",
                   help="also create and delete a group from this empty seed group; "
                        "only in a disposable Set")
    p.add_argument("--check", action="store_true", help="offline: manifest + coverage only")
    p.add_argument("--scratch-writes", action="store_true",
                   help="temporarily enable disposable proof writes; restore safe defaults")
    args = p.parse_args(argv)
    buf = io.StringIO()
    state: dict = {}
    code = 2
    try:
        with (
            scratch_policy(args.scratch_writes and not args.check),
            redirect_stdout(_Tee(sys.stdout, buf)),
        ):
            code = execute(args, state)
    finally:
        if "results" in state and not args.no_evidence:
            subset = bool(args.only)
            write_evidence(state["results"], state["gaps"], state, code, buf.getvalue(), subset)
            print(f"evidence: {evidence_paths(subset)[0]}")
    return code


if __name__ == "__main__":
    sys.exit(main())
