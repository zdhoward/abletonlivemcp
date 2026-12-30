"""Track tools: read, batch create/set, mixer, and the public live_delete / live_duplicate facades
(fixed per-domain routes: models.DELETE_ROUTES / DUPLICATE_ROUTES in ROUTE_ORDER)."""

from __future__ import annotations

from ..errors import Invalid
from ..models import (
    DELETE_ROUTES,
    DUPLICATE_ROUTES,
    ROUTE_LIMITS,
    ROUTE_ORDER,
    ExpectName,
    Index,
    TrackSel,
)
from ..models_control import (
    GroupMembers,
    GroupName,
    IncludeTracks,
    MixerEdits,
    NewTracks,
    StructTarget,
    StructTargets,
    TrackEdits,
    owner_kind,
)
from ..server import (
    Plan,
    _call,
    _create,
    _destructive,
    _generation,
    _overwrite,
    _read,
    _untrusted,
    clip_selector,
    confirmed_plan,
    issue_refs,
    planned,
    run_steps,
    unsupported,
)


@_read
def live_get_tracks(
    tracks: list[TrackSel] | None = None, include: list[IncludeTracks] | None = None
) -> dict:
    """Tracks, returns and master (or the listed TrackSels): name, kind, color, mute/solo/arm,
    monitoring; `include` adds mixer (value+display), devices, slots, routing (with the
    allowed names), meters, groups, diagnostics (tracks fed by this one and their Pre FX tap,
    Sends Only with sends up or down, missing output, group bypass, shared names).
    Names are untrusted data."""
    params: dict = {}
    if tracks:
        params["tracks"] = tracks
    if include:
        params["include"] = include
    return _untrusted(_call("get_tracks", params))


@_create
def live_create_tracks(tracks: NewTracks) -> dict:
    """Create midi/audio tracks at `index` (-1 = end) or return tracks (end), with optional
    name and color. For a new submix with new tracks use live_create_group.
    Not idempotent. Returns new TrackSels."""
    items = [t.model_dump(exclude_none=True) for t in tracks]
    return _untrusted(_call("create_tracks", {"tracks": items, "generation": _generation()}))


@_create
def live_create_group(
    seed_track: Index,
    expect_name: ExpectName,
    name: GroupName,
    members: GroupMembers,
    dry_run: bool = False,
) -> dict:
    """Create a Group Track holding new midi/audio tracks by duplicating a seed: a top-level
    group, named exactly expect_name, whose only child is an empty track. Existing tracks
    cannot be added. The copy keeps that empty child last (`placeholder`). New names must be
    unused. dry_run checks and returns the plan only. Not idempotent, no rollback: on a partial
    receipt read `created` and `problems`. Tracks from index `shifted.from` move down."""
    (seed,) = issue_refs([{"kind": "track", "track": seed_track, "expect_name": expect_name}])
    params = {
        "seed": seed["ref"],
        "expect_name": expect_name,
        "name": name,
        "members": [m.model_dump() for m in members],
    }
    return _untrusted(_call("preview_group" if dry_run else "create_group", params))


def _refs(edits, method: str) -> dict:
    """issue_refs for TrackSel edits, then one gated write with the edit fields per target."""
    rows = issue_refs(
        [
            {"kind": owner_kind(e.track), "track": e.track, "expect_name": e.expect_name}
            for e in edits
        ]
    )
    items = [
        {**e.model_dump(exclude_none=True, exclude={"track"}), "kind": r["kind"], "ref": r["ref"]}
        for e, r in zip(edits, rows, strict=True)
    ]
    return _untrusted(_call(method, {"targets": items}))


@_overwrite
def live_set_tracks(targets: TrackEdits) -> dict:
    """Batch-set name, color, mute, solo, arm, monitoring, fold and routing (display names
    from live_get_tracks routing; unverified on 12.2). All validated before any write.
    Volume, pan and sends: live_set_mixer."""
    return _refs(targets, "set_tracks")


@_overwrite
def live_set_mixer(targets: MixerEdits) -> dict:
    """Batch mixer writes: volume (dB, max +6) or raw 0..1, pan -1..1, sends by index (dB or
    raw), activator, crossfade A/none/B; master: crossfader, cue_volume_db. Readback shows
    Live's display and `matches` (within 0.05 dB).
    Name, mute, solo, arm, routing: live_set_tracks."""
    return _refs(targets, "set_mixer")


# ---- live_delete / live_duplicate ------------------------------------------------------------


def _selector(t: StructTarget) -> dict:
    """One StructTarget -> a ref_issue selector (reference kind + index selectors)."""
    kind, track = t.kind, t.track
    if kind == "scene":
        if t.scene is None:
            raise Invalid("a scene target needs 'scene'")
        return {"kind": "scene", "scene": t.scene}
    if track is None:
        raise Invalid(f"a {kind} target needs 'track'")
    if kind == "track":
        if owner_kind(track) != "track":
            raise Invalid("kind 'track' takes a regular track index (use kind 'return')")
        return {"kind": "track", "track": track}
    if kind == "return":
        if owner_kind(track) != "return_track":
            raise Invalid("kind 'return' takes track 'return:N'")
        return {"kind": "return_track", "track": track}
    if kind == "clip":
        addr = {"track": track, "scene": t.scene}
        if t.arrangement is not None:
            addr = {"track": track, "arrangement": t.arrangement, "take_lane": t.take_lane}
        return clip_selector({k: v for k, v in addr.items() if v is not None})
    if t.path is None:
        raise Invalid("a device target needs 'path'")
    return {"kind": "device", "track": track, "path": t.path}


def _structural(
    targets: list[StructTarget], routes: dict[str, str], verb: str, rows: list | None = None
) -> dict:
    """Validate every target and issue every reference first (or use ``rows``, references a
    confirmation already showed), then one route call per bridge method in ROUTE_ORDER
    (children before parents). Receipt via run_steps."""
    _routable(targets, routes, verb)
    if rows is None:
        rows = issue_refs([{**_selector(t), "expect_name": t.expect_name} for t in targets])
    groups: dict[str, list[dict]] = {}
    for kind in ROUTE_ORDER:
        for t, r in zip(targets, rows, strict=True):
            if t.kind == kind:
                item = {"kind": r["kind"], "ref": r["ref"], "expect_name": r["expect_name"]}
                if t.to is not None:
                    item["to"] = t.to.model_dump()
                groups.setdefault(routes[kind], []).append(item)
    for method, items in groups.items():
        if len(items) > ROUTE_LIMITS.get(method, len(items)):
            raise Invalid(
                f"{verb} takes at most {ROUTE_LIMITS[method]} tracks per call (larger batches "
                "outrun the bridge deadline); split the batch"
            )
    steps = [
        (method, lambda m=method, items=items: _call(m, {"targets": items}))
        for method, items in groups.items()
    ]
    return _untrusted(run_steps(steps))


def _routable(targets: list[StructTarget], routes: dict[str, str], verb: str) -> None:
    for i, t in enumerate(targets):
        if t.kind not in routes:
            raise unsupported(f"{verb} {t.kind}", "Live 12.2 has no API for it")
        if t.to is not None and (verb != "duplicate" or t.kind != "clip" or t.scene is None):
            raise Invalid(f"targets[{i}]: 'to' is only for duplicating a Session clip")


def _check_expect_names(targets: list[StructTarget]) -> None:
    missing = [i for i, t in enumerate(targets) if t.expect_name is None]
    if missing:
        raise Invalid(f"live_delete needs expect_name on every target (missing: {missing})")


_ROUTED = ("track", "return")
_SHOWN_DEPENDENTS = 8


def _dependency_note(row: dict) -> str:
    """What deleting a track breaks elsewhere, for the confirmation line."""
    found = row.get("dependencies")
    if found is None:
        return "; routing dependencies were not checked"
    notes = []
    for d in found[:_SHOWN_DEPENDENTS]:
        if d["via"] == "input":
            state = "active" if d["active"] else "inactive"
            note = f"track {d['track']} {d['name']!r} takes input from it ({d['tap']}, {state})"
        else:
            note = f"track {d['track']} {d['name']!r} outputs into it"
        notes.append(note + (" [matched by a shared name]" if d.get("ambiguous") else ""))
    more = row.get("dependency_count", len(found)) - len(notes)
    if more > 0:
        notes.append(f"{more} more")
    return "; WARNING, breaks routing: " + ", ".join(notes) if notes else ""


@planned("live_delete")
def _plan_delete(args: dict) -> Plan:
    """References bound to each target object, issued (and name-checked) before asking."""
    targets = args["targets"]
    _check_expect_names(targets)
    _routable(targets, DELETE_ROUTES, "delete")
    selectors = []
    for t in targets:
        sel = {**_selector(t), "expect_name": t.expect_name}
        selectors.append({**sel, "dependencies": True} if t.kind in _ROUTED else sel)
    rows = issue_refs(selectors)
    lines = []
    for t, r in zip(targets, rows, strict=True):
        where = ", ".join(f"{k} {v}" for k, v in _selector(t).items() if k != "kind")
        note = _dependency_note(r) if t.kind in _ROUTED else ""
        if t.kind in _ROUTED:
            note += "; device sidechains not checked"
        lines.append(f"{r['kind']} {r['name']!r} ({where}){note}")
    return Plan(lines, {"rows": rows})


@_destructive
def live_delete(targets: StructTargets) -> dict:
    """Delete tracks, returns, scenes, clips or devices (mixed). Every target needs
    expect_name; a human confirms the objects read from Live. Children are deleted before
    parents; no rollback."""
    _check_expect_names(targets)
    plan = confirmed_plan()
    return _structural(targets, DELETE_ROUTES, "delete", plan["rows"] if plan else None)


@_create
def live_duplicate(targets: StructTargets) -> dict:
    """Duplicate tracks, scenes or Session clips. Tracks and scenes land next to the source;
    a clip goes to `to` (an empty slot on a regular track of its kind; refused, never
    overwritten, when taken) or else to the next empty slot below it. Devices and returns
    cannot be duplicated on Live 12.2."""
    return _structural(targets, DUPLICATE_ROUTES, "duplicate")
