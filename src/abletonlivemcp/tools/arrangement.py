"""Toolset `arrangement`: arrangement reads, clips and cue points (limits: P-08/P-19)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from ..errors import Invalid
from ..models import Index, ResponseFormat, TrackSel
from ..models_clips import (
    ArrangementEdit,
    CueAdd,
    CueEdit,
    NewArrangementClip,
    RollbackReceipt,
    Span,
    check_note_total,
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
    shape,
)
from .clips import check_clip_grooves, fields

Part = Literal["clips", "cues", "take_lanes"]
CONCISE = ("arrangement", "name", "kind", "start", "end", "muted")


@_read
def live_get_arrangement(
    tracks: list[TrackSel] | None = None,
    range: Span | None = None,  # noqa: A002 - the planned parameter name
    include: list[Part] | None = None,
    response_format: ResponseFormat = "concise",
    cursor: Annotated[str, Field(max_length=64)] | None = None,
) -> dict:
    """Arrangement clips and cues indexed by start, take lanes, song length and loop.
    Detailed clips include has_groove. For index/name use live_get_clips(detail=True).
    With tracks check truncated. Otherwise follow cursor (single use, 10 min) with unchanged
    arguments until absent, including partial tracks. Group rows have group=true.
    Pages cap clips and lanes at 256 each or ~4096 scanned. Over 256 clips per track/lane
    or 16 requested take lanes per track refuses (beyond_scope)."""
    params = {"include": include or ["clips", "cues"]}
    if tracks is not None:
        params["tracks"] = tracks
    if cursor is not None:
        params["cursor"] = cursor
    if range is not None:
        params["range"] = range
    out = _call("get_arrangement", params)
    for row in out.get("tracks", []):
        for holder in [row, *row.get("take_lanes", [])]:
            if "clips" in holder:
                holder["clips"] = shape(holder["clips"], response_format, CONCISE)
    return _untrusted(out)


@planned("live_create_arrangement_clips")
def _plan_replace(args: dict) -> Plan:
    """replace=True: track references plus references to the clips each target deletes."""
    if args.get("reversible"):
        raise Invalid("reversible creation cannot replace existing clips")
    clips = args["clips"]
    tracks = issue_refs([{"kind": "track", "track": c.track} for c in clips])
    expect: list[list[str] | None] = []
    lines: list[str] = []
    for c in clips:
        if not (c.replace and c.kind == "from_session" and c.scene is not None):
            expect.append(None)  # nothing replaced here (the bridge refuses a bad replace)
            continue
        (source,) = _call("get_clips", {"clips": [{"track": c.track, "scene": c.scene}]})["clips"]
        if source.get("empty") or not isinstance(source.get("length"), int | float):
            expect.append(None)
            continue
        end = c.start + float(source["length"])
        (row,) = _call("get_arrangement", {"tracks": [c.track], "include": ["clips"]})["tracks"]
        hits = [k for k in row.get("clips", ()) if k["start"] < end and k["end"] > c.start]
        sels = [
            {"kind": "arr_clip", "track": c.track, "arrangement": k["arrangement"]} for k in hits
        ]
        found = issue_refs(sels) if sels else []  # nothing in the way: replace deletes nothing
        expect.append([r["ref"] for r in found])
        lines += [
            f"arrangement clip {r['name']!r} at beats {r.get('start_time')}-{r.get('end_time')}"
            f" on track {c.track}"
            for r in found
        ]
    return Plan(lines, {"tracks": tracks, "expect": expect})


@_create
def live_create_arrangement_clips(
    clips: list[NewArrangementClip], reversible: bool = False
) -> dict:
    """New arrangement clips at `start` beats: MIDI (length, notes) or audio (absolute file;
    placed after the track's last clip), or from_session (scene index on the same track).
    Overlaps refuse. replace=True deletes only clips wholly
    inside the destination span (needs the local delete permission and your confirmation).
    Take lanes refuse. reversible=True (MIDI only) returns rollback.receipt for
    live_revert_arrangement_clips."""
    if reversible and any(c.replace for c in clips):
        raise Invalid("reversible creation cannot replace existing clips")
    check_note_total(clips)
    plan = None
    if any(c.replace for c in clips):  # the confirmed clips (or, unconfirmed, read now)
        plan = confirmed_plan() or _plan_replace({"clips": clips}).data
        refs = plan["tracks"]
    else:
        refs = issue_refs([{"kind": "track", "track": c.track} for c in clips])
    targets = [{"ref": r["ref"], **fields(c, ("track",))} for r, c in zip(refs, clips, strict=True)]
    if plan is not None:
        for target, expect in zip(targets, plan["expect"], strict=True):
            if expect is not None:
                target["expect_replace"] = expect
    params: dict = {"targets": targets}
    if reversible:
        params["reversible"] = True
    return _call("create_arrangement_clips", params)


@planned("live_revert_arrangement_clips")
def _plan_revert(args: dict) -> Plan:
    """Resolve the affected clips before asking. Refuse if any changed."""
    seen = _call("preview_created_arrangement_clips", {"receipt": args["receipt"]})
    if not seen["revertible"]:
        rows = [r for r in seen["clips"] if r["state"] != "unchanged"]
        changed = [f"{r['index']} ({r['state']})" for r in rows]
        raise Invalid(
            "nothing can be reverted: clips changed since that call: " + ", ".join(changed)
        )
    data = {"receipt": args["receipt"], "generation": seen["generation"]}
    if seen.get("kind") == "edited":
        return Plan([_restore_line(r) for r in seen["clips"]], {"edited": True, **data}, "restores")
    lines = [
        f"arrangement clip {r['name']!r} at beats {r['start']}-{r['end']} on track {r['track']}"
        f" ({r['notes']} notes)"
        for r in seen["clips"]
    ]
    return Plan(lines, {"edited": False, **data})


def _restore_line(row: dict) -> str:
    back = row["restores"]
    line = (
        f"arrangement clip {row['name']!r} at beats"
        f" {row['start']}-{row['end']} on track {row['track']}: {row['notes']} notes now,"
        f" {back['notes']} after the restore"
    )
    if back["fields"]:
        line += "; sets " + ", ".join(f"{k}={v!r}" for k, v in back["fields"].items())
    if back["recreated_notes"]:
        line += f"; {back['recreated_notes']} notes return with new ids, without MPE expression"
    return line


@_destructive
def live_revert_arrangement_clips(receipt: RollbackReceipt) -> dict:
    """Revert one call made with reversible=True, by its rollback.receipt: delete the clips
    live_create_arrangement_clips made, or restore the MIDI clips live_edit_arrangement_clips or
    live_edit_notes changed (removed notes return with new note_ids, without MPE expression). A
    human first sees every clip and confirms. If any of them was edited, moved, replaced or
    deleted since, or another Set is open, nothing is written. Other clips are never touched.
    Needs edit and confirmation, plus delete for created clips. Session-only receipts."""
    plan = confirmed_plan()
    if plan is None:
        raise Invalid("a revert needs a human confirmation")
    params = {"receipt": plan["receipt"], "generation": plan["generation"]}
    if plan["edited"]:
        return _call("restore_edited_arrangement_clips", params)
    return _call("delete_created_arrangement_clips", params)


SHAPES = {"move_to", "to_track", "end_at", "split_at"}


def _arrange(targets: list[ArrangementEdit], shaped: list[set], reversible: bool) -> dict:
    """The move, resize and split half of live_edit_arrangement_clips."""
    if reversible:
        raise Invalid("moving, resizing and splitting are not reversible here; use live_undo")
    for i, (t, keys) in enumerate(zip(targets, shaped, strict=True)):
        if not keys or fields(t, ("clip", "expect_name")).keys() != keys:
            raise Invalid(f"targets[{i}]: give layout (move, resize, split) or fields, not both")
    others = [t.to_track for t in targets if t.to_track is not None]
    refs = issue_refs(
        [{**clip_selector(t.clip), "expect_name": t.expect_name} for t in targets]
        + [{"kind": "track", "track": track} for track in others]
    )
    items = []
    for r, t in zip(refs, targets, strict=False):
        item = {"kind": r["kind"], "ref": r["ref"], "expect_name": r["expect_name"]}
        item.update(fields(t, ("clip", "expect_name", "to_track")))
        if t.to_track is not None:
            item["other_track"] = True
        items.append(item)
    to_tracks = [{"ref": r["ref"]} for r in refs[len(targets) :]]
    return _call("arrange_clips", {"targets": items, "to_tracks": to_tracks})


@_create
def live_copy_arrangement(
    start: Annotated[float, Field(ge=0)],
    end: Annotated[float, Field(gt=0)],
    to: Annotated[float, Field(ge=0)],
    tracks: Annotated[list[Index], Field(min_length=1, max_length=64)],
    times: Annotated[int, Field(ge=1, le=64)] = 1,
    to_track: Index | None = None,
) -> dict:
    """Copy what the `tracks` hold between beats start..end to beat `to`, `times` in a row
    (repeat a bar, double a chorus), or one track's part onto `to_track`. Clips over an edge are
    cut there. The destination must be free; track automation is not copied. At most 128 new
    clips; clip_envelopes_lost marks copies Live made without their clip envelopes."""
    ids = [*tracks, *([] if to_track is None else [to_track])]
    refs = [{"ref": r["ref"]} for r in issue_refs([{"kind": "track", "track": i} for i in ids])]
    params = {"start": start, "end": end, "to": to, "times": times}
    params.update(targets=refs[: len(tracks)], to_tracks=refs[len(tracks) :])
    return _call("copy_arrangement", params)


@_overwrite
def live_edit_arrangement_clips(targets: list[ArrangementEdit], reversible: bool = False) -> dict:
    """Set arrangement clip fields (as live_set_clips), or move (move_to beat and/or to_track),
    resize (end_at) or split (split_at) clips, one of those per clip and in a call without
    fields. Where a clip lands must be free; track automation stays where it is. Take-lane clips
    refuse. Assign groove={index, expect_name} from the Groove Pool.
    reversible=True (MIDI clips without looping, loop, markers, groove or layout edits) returns
    rollback.receipt for live_revert_arrangement_clips."""
    shaped = [fields(t, ("clip", "expect_name")).keys() & SHAPES for t in targets]
    if any(shaped):
        return _arrange(targets, shaped, reversible)
    check_clip_grooves(targets)
    refs = issue_refs([{**clip_selector(t.clip), "expect_name": t.expect_name} for t in targets])
    items = [
        {"ref": r["ref"], "expect_name": r["expect_name"], **fields(t, ("clip",))}
        for r, t in zip(refs, targets, strict=True)
    ]
    params: dict = {"targets": items}
    if reversible:
        params["reversible"] = True
    return _call(
        "edit_arrangement_clips_reversible" if reversible else "edit_arrangement_clips", params
    )


@planned("live_set_cue_points")
def _plan_cues(args: dict) -> Plan:
    """Cue references, issued now, bound to each cue's object and time."""
    cues = args.get("cues") or []
    refs = issue_refs([{"kind": "cue", "cue": c.cue} for c in cues]) if cues else []
    lines = [
        f"cue {r['name']!r} at beat {r.get('time')} (index {c.cue})"
        for r, c in zip(refs, cues, strict=True)
        if c.action == "delete"
    ]
    return Plan(lines, {"refs": refs})


@_overwrite
def live_set_cue_points(cues: list[CueEdit] | None = None, add: list[CueAdd] | None = None) -> dict:
    """Rename/jump/delete cues (index from live_get_arrangement) and add cues (transport
    stopped). Live 12.2 puts a new cue on the nearest bar: the result gives its `time` and the
    `requested` one. A cue at that time, or alone on that bar, is reused; another cue within
    half a bar refuses the add. Deleting needs the local delete permission and your
    confirmation. Adds and deletes run as an operation: poll live_get_operation only while it is
    pending; ready, failed and unknown are final. Then read its result `status` (complete,
    partial, not_applied) and any `cleanup_issue` (the playhead was not put back). After
    unknown, read the cues and playhead back before any further write. Not one undo step."""
    plan = confirmed_plan()  # deletes: the cues the human confirmed
    if plan is not None:
        refs = plan["refs"]
    else:
        refs = issue_refs([{"kind": "cue", "cue": c.cue} for c in cues]) if cues else []
    params: dict = {
        "cues": [
            {"cue": r["ref"], **fields(c, ("cue",))} for r, c in zip(refs, cues or [], strict=True)
        ]
    }
    if add:
        params["add"] = [a.model_dump(exclude_none=True) for a in add]
        params["generation"] = _generation()
    return _call("set_cue_points", params)
