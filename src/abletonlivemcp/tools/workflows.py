"""Toolset `workflows`: engineering requests turned into reviewed plans. Nothing here writes.

Inserts become ordinary live_plan_chain plans, so live_build_chain builds them with its own
checks. Buses are answered from the group membership and routing Live reports now.
"""

from __future__ import annotations

import inspect
from typing import Annotated

from pydantic import Field

from .. import chain, engineering, server
from ..chain import Refusal, read_target
from ..models import ExpectName, Index, TrackSel, _Model
from ..server import ToolFailure, _call, _read, _untrusted
from .chain import live_plan_chain

GROUP_TOOL = "live_create_group"
# Glue Compressor shows bare numbers such as ".6", which the display solver cannot parse, so its
# switched controls are written by position. The receipt still shows Live's own display.
RATIOS = {2: 0, 4: 1, 10: 2}
ATTACKS_MS = {0.01: 0, 0.1: 1, 0.3: 2, 1: 3, 3: 4, 10: 5, 30: 6}
RELEASES_S = {0.1: 0, 0.2: 1, 0.4: 2, 0.6: 3, 0.8: 4, 1.2: 5, "auto": 6}


def _number(low: float, high: float):
    return Annotated[float, Field(ge=low, le=high, allow_inf_nan=False)]


class MixSettings(_Model):
    """Values for one task; a value the task does not use is refused."""

    frequency_hz: _number(20, 20000) | None = None
    gain_db: _number(-35, 35) | None = None
    threshold_db: _number(-40, 0) | None = None
    ratio: float | None = Field(default=None, description="Glue: 2, 4 or 10")
    attack_ms: float | None = Field(default=None, description="Glue: 0.01, 0.1, 0.3, 1, 3, 10, 30")
    release_s: float | str | None = Field(
        default=None, description="Glue: 0.1, 0.2, 0.4, 0.6, 0.8, 1.2 or 'auto'"
    )
    makeup_db: _number(0, 20) | None = None


# task -> (required settings, optional settings)
SETTINGS = {
    "low_cut": (("frequency_hz",), ()),
    "high_cut": (("frequency_hz",), ()),
    "gain_trim": (("gain_db",), ()),
    "glue_compression": (("threshold_db",), ("ratio", "attack_ms", "release_s", "makeup_db")),
    "bus": ((), ()),
}


def _step(position: str, value, table: dict) -> dict:
    if value not in table:
        raise Refusal("invalid_setting", f"{position} must be one of {list(table)}, not {value!r}")
    return {"raw": table[value]}


def _stage(kind: str, given: dict) -> dict:
    """One exact stock device stage, using parameter names measured on Live 12.2. The build finds
    Utility's "Gain" on the loaded device, which newer versions call "Output"
    (chain.CONTROL_ROLES)."""
    if kind in ("low_cut", "high_cut"):
        band, shape = (1, "High Pass 12dB") if kind == "low_cut" else (8, "Low Pass 12dB")
        return {
            "device": "EQ Eight",
            "params": {
                f"{band} Filter On A": True,
                f"{band} Filter Type A": shape,
                f"{band} Frequency A": f"{given['frequency_hz']:g} Hz",
            },
        }
    if kind == "gain_trim":
        return {"device": "Utility", "params": {"Gain": f"{given['gain_db']:g} dB"}}
    params: dict = {"Threshold": f"{given['threshold_db']:g} dB"}
    if "ratio" in given:
        params["Ratio"] = _step("ratio", given["ratio"], RATIOS)
    if "attack_ms" in given:
        params["Attack"] = _step("attack_ms", given["attack_ms"], ATTACKS_MS)
    if "release_s" in given:
        params["Release"] = _step("release_s", given["release_s"], RELEASES_S)
    if "makeup_db" in given:
        params["Makeup"] = f"{given['makeup_db']:g} dB"
    return {"device": "Glue Compressor", "params": params}


def _check_settings(kind: str, settings: MixSettings | None) -> dict:
    model = MixSettings.model_validate(settings or {})
    given = model.model_dump(exclude_none=True)
    required, optional = SETTINGS[kind]
    extra = sorted(set(given) - set(required) - set(optional))
    if extra:
        raise Refusal("invalid_setting", f"{kind} does not use {extra}")
    missing = [n for n in required if n not in given]
    if missing:
        raise Refusal("missing_setting", f"{kind} needs {missing}; no value is guessed")
    return given


# ---- groups ----------------------------------------------------------------------------------


class _Set:
    """Tracks, membership and routing findings from one fresh read."""

    def __init__(self):
        reply = chain.read_tracks(_call, (*chain.GROUP_READS, "devices"))
        self.generation = reply["generation"]
        self.rows = {r["track"]: r for r in reply["tracks"]}

    def row(self, track, expect_name=None) -> dict:
        row = self.rows.get(track)
        if row is None:
            raise Refusal("not_found", f"track {track!r} is not in the open Set")
        if expect_name is not None and row["name"] != expect_name:
            raise Refusal("name_mismatch", f"expected {expect_name!r}, found {row['name']!r}")
        return row

    def groups(self) -> list[dict]:
        return [r for r in self.rows.values() if r["kind"] == "group"]

    def parents(self, track) -> list[int]:
        """Enclosing groups, nearest first."""
        found: list[int] = []
        parent = self.rows[track].get("group")
        while parent is not None and parent not in found:
            found.append(parent)
            parent = self.rows.get(parent, {}).get("group")
        return found

    def children(self, group) -> list[int]:
        return [t for t, r in self.rows.items() if r.get("group") == group]

    def sources(self, group) -> set[int]:
        """Every non-group track inside, nested groups included."""
        return {
            t
            for t, r in self.rows.items()
            if isinstance(t, int) and r["kind"] != "group" and group in self.parents(t)
        }

    def describe(self, group) -> dict:
        inside = [t for t in self.rows if isinstance(t, int) and group in self.parents(t)]
        issues = [
            {"track": t, "name": self.rows[t]["name"], **issue}
            for t in [group, *inside]
            for issue in (self.rows[t].get("diagnostics") or {}).get("issues", [])
        ]
        row = self.rows[group]
        return {
            "track": group,
            "name": row["name"],
            "members": [
                {"track": t, "name": self.rows[t]["name"], "kind": self.rows[t]["kind"]}
                for t in self.children(group)
            ],
            "devices": [d["name"] for d in row.get("devices", [])],
            "issues": issues,
        }


def _group_warnings(group: dict) -> list[str]:
    out = []
    if not group["members"]:
        out.append("the group has no members, so nothing passes through it")
    bypass = [i["track"] for i in group["issues"] if i["code"] == "group_bypass"]
    if bypass:
        out.append(
            f"tracks {bypass} bypass their immediate parent (group_bypass). "
            "Agree on any routing change first"
        )
    unknown = [i["track"] for i in group["issues"] if i["code"] == "group_route_unknown"]
    if unknown:
        out.append(
            f"Unresolved group routing on tracks {unknown} (group_route_unknown). "
            "Check output.evidence before assuming which inserts process these tracks."
        )
    return out


def _refresh() -> dict:
    return {
        "tool": "live_get_tracks",
        "args": {"include": ["groups", "routing", "diagnostics"]},
        "why": "indices shift after grouping; read them again before any other edit",
    }


def _seed_step(live: _Set, name: str | None) -> dict:
    """How to make a new group with new tracks. The arguments are given only when the registered
    tool really takes them; its own dry run makes the full check of the seed."""
    seeds = []
    for g in live.groups():
        inside = [live.rows[t] for t in live.children(g["track"])]
        if (
            g.get("group") is None
            and len(inside) == 1
            and inside[0]["kind"] != "group"
            and not g.get("devices")
            and not inside[0].get("devices")
        ):
            seeds.append({"track": g["track"], "name": g["name"]})
    spec = server.SPECS.get(GROUP_TOOL)
    enabled = spec is not None and spec.toolset in server.ENABLED
    fields = list(inspect.signature(spec.fn).parameters) if spec else []
    args = None
    if enabled and len(seeds) == 1 and {"seed_track", "expect_name", "name"} <= set(fields):
        args = {"seed_track": seeds[0]["track"], "expect_name": seeds[0]["name"]}
        if name:
            args["name"] = name
        if "dry_run" in fields:
            args["dry_run"] = True
    return {
        "tool": GROUP_TOOL,
        "available": enabled,
        "args": args,
        "missing": [f for f in fields if f not in (args or {})],
        "seeds": seeds,
        "why": "only for a new group of newly created tracks: it duplicates a seed group that "
        "holds one empty track, and cannot take existing tracks"
        + ("" if seeds else ". This Set has no candidate seed; make one in Live first")
        + ("" if enabled else f". {GROUP_TOOL} is not enabled in this session"),
    }


def _manual_group(rows: list[dict], name: str | None) -> list[str]:
    picked = ", ".join(f"{r['track']} {r['name']!r}" for r in rows)
    steps = [f"In Live, select tracks {picked} and choose Edit > Group Tracks."]
    if name:
        steps.append(f"Rename the new group to {name!r}.")
    return steps


def _bus_reply(status: str, group=None, warnings=(), manual=(), following=(), **extra) -> dict:
    return {
        "status": status,
        "plan": None,
        "group": group,
        "warnings": list(warnings),
        "manual_steps": list(manual),
        "next": list(following),
        **extra,
    }


def _reuse(live: _Set, track: int, wanted: set[int] | None) -> dict:
    group = live.describe(track)
    warnings = _group_warnings(group)
    others = sorted(live.sources(track) - wanted) if wanted is not None else []
    if others:
        warnings.insert(0, f"the group also carries tracks {others}; its inserts affect them too")
    return _bus_reply(
        "review" if warnings else "reuse",
        group,
        warnings,
        following=[
            {
                "tool": "live_plan_mix",
                "args": {"track": track, "expect_name": group["name"]},
                "why": "add `task` and `settings` to plan an insert on this group",
            }
        ],
    )


def _leaves(live: _Set, members: list[int]) -> set[int]:
    """Requested tracks; a requested group stands for everything inside it."""
    out: set[int] = set()
    for t in members:
        out |= live.sources(t) if live.row(t)["kind"] == "group" else {t}
    return out


def _bus(live: _Set, track, expect_name, members, name) -> dict:
    if track is not None:
        row = live.row(track, expect_name)
        if row["kind"] in ("return", "master"):
            raise Refusal(
                "wrong_target",
                f"{track!r} is not a submix; use sends for a return and inserts for Main",
            )
        if row["kind"] == "group":
            wanted = _leaves(live, members) if members else None
            outside = sorted(wanted - live.sources(track)) if wanted else []
            if outside:
                raise Refusal(
                    "wrong_target",
                    f"tracks {outside} are not in group {track} {row['name']!r}",
                )
            return _reuse(live, track, wanted)
        members = [track, *(m for m in members or [] if m != track)]
    if members:
        members = list(dict.fromkeys(members))
        rows = [live.row(m) for m in members]
        shared = [g for g in live.parents(members[0]) if all(g in live.parents(m) for m in members)]
        if shared:
            return _reuse(live, shared[0], _leaves(live, members))
        warnings = [
            f"track {m} is already inside group {live.parents(m)[0]}; grouping it elsewhere "
            "changes its signal path"
            for m in members
            if live.parents(m)
        ]
        return _bus_reply(
            "manual", None, warnings, _manual_group(rows, name), [_refresh()],
        )  # fmt: skip
    groups = live.groups()
    named = [g for g in groups if name and g["name"].strip().casefold() == name.strip().casefold()]
    if len(named) == 1:
        return _reuse(live, named[0]["track"], None)
    why = "several groups share that name" if named else "no single matching group is known"
    return _bus_reply(
        "needs_input",
        None,
        [
            f"{why}; pass `members` for existing tracks or `track` for one of `candidates`. "
            "`next` applies only to a new group of new tracks"
        ],
        following=[] if named else [_seed_step(live, name), _refresh()],
        candidates=[live.describe(g["track"]) for g in named or groups],
    )


# ---- inserts ---------------------------------------------------------------------------------


def _insert(live: _Set, kind: str, track, expect_name, given: dict, append: bool) -> dict:
    if track is None:
        raise Refusal("missing_target", f"{kind} needs `track`")
    row = live.row(track, expect_name)
    stage = _stage(kind, given)
    devices = [d["name"] for d in row.get("devices", [])]
    is_group = row["kind"] == "group"
    group = live.describe(track) if is_group else None
    warnings = _group_warnings(group) if group else []
    if devices and not append:
        raise Refusal(
            "occupied",
            f"track {track} {row['name']!r} already has {devices}. Adjust a matching device with "
            "live_get_device_parameters and live_set_device_parameters, or pass append=true to "
            "add after them",
        )
    if row["kind"] == "midi":
        types = {d.get("type") for d in read_target(_call, track)[3]}
        if "instrument" not in types:
            raise Refusal(
                "wrong_target",
                f"MIDI track {track} {row['name']!r} has no instrument, so no audio to process",
            )
    if devices and kind == "gain_trim":
        warnings.append(
            f"Utility lands after {devices}: this trims their output, not their input. For input "
            "trim use clip gain or place Utility first"
        )
    try:
        plan = live_plan_chain(track, [stage], append=append)
    except ToolFailure as exc:
        if not is_group or "target_changed" in str(exc):
            raise
        raise ToolFailure(
            f"group insert on track {track} {row['name']!r} could not be planned: {exc}. Live "
            f"itself accepts effects on Group Tracks: add {stage['device']} there by hand, then "
            "set it with live_set_device_parameters. Do not put it on the members instead"
        ) from exc
    target = plan["target"]
    if (target["generation"], target["name"]) != (live.generation, row["name"]):
        raise Refusal("target_changed", "the Set changed while planning; plan again")
    if is_group and plan["signal_path"] != chain.signal_path(list(live.rows.values()), track):
        raise Refusal("target_changed", "the group changed while planning; plan again")
    return {
        "status": "review" if warnings else "ready",
        "plan": plan,
        "group": group,
        "warnings": warnings,
        "manual_steps": [],
        "next": [
            {
                "tool": "live_build_chain",
                "args": {"plan_id": plan["plan_id"]},
                "why": "builds exactly this plan once; check the receipt's displays",
            }
        ],
    }


@_read
def live_plan_mix(
    task: Annotated[str, Field(min_length=1, max_length=80)],
    track: TrackSel | None = None,
    expect_name: ExpectName | None = None,
    settings: MixSettings | None = None,
    members: Annotated[list[Index], Field(min_length=1, max_length=64)] | None = None,
    name: ExpectName | None = None,
    append: bool = False,
) -> dict:
    """Turn an engineering term into a reviewed plan; never changes Live. Inserts (low cut, high
    cut, gain trim, glue compression) need `track` + `settings` and return a live_build_chain
    plan_id. Bus terms (mix bus, drum bus, submix) take `members`, a group `track` or a
    group `name`, and report the group to reuse or how to group. Follow `next`."""
    kind = engineering.workflow(task)
    if kind is None:
        found = engineering.lookup(task)
        hint = found.get("guidance") or f"supported: {sorted(SETTINGS)}"
        raise Refusal("unsupported_task", f"no plan for {task!r}. {hint}")
    given = _check_settings(kind, settings)
    if expect_name is not None and track is None:
        raise Refusal("missing_target", "`expect_name` needs `track`")
    if kind == "bus":
        if append:
            raise Refusal("invalid_setting", "`append` is only for inserts")
    elif members or name:
        raise Refusal("invalid_setting", "`members` and `name` are only for bus tasks")
    live = _Set()
    if kind == "bus":
        reply = _bus(live, track, expect_name, members, name)
    else:
        reply = _insert(live, kind, track, expect_name, given, append)
    return _untrusted({"task": kind, "generation": live.generation, **reply})
