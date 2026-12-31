"""Scoped rollback of one call's MIDI arrangement clips: those it made, or those it edited.

A creation with ``reversible: true`` leaves a receipt here: the exact clip objects it made and
what each held right after the call. The receipt only ever authorizes deleting those objects, and
only while every one is still the same object on the same track with the same content. One changed,
replaced or missing clip refuses the whole revert before anything is deleted. ``Song.undo`` is
never used: it would also revert whatever a person did since.

An edit (``edit_arrangement_clips`` or ``edit_notes``) with ``reversible: true`` leaves an edit
receipt: each clip's content before and right after the call. Its revert writes back only what the
call changed, under the same checks. Removed notes are added again: every field the API exposes
returns, but they get new note ids and lose per-note expression (MPE), which Live does not expose.
Loop, marker and looping edits are refused as reversible: they can change a clip's span on the
timeline and so its neighbours, and restoring that is unmeasured.

Receipts live in memory, for the open Set only (a new safety generation voids them); the oldest is
dropped past ``MAX_RECEIPTS``. Clients hold a random token. ``dom_arrangement.METHODS`` declares
the handlers; ``delete_created_arrangement_clips`` also needs the ``delete`` permission.

Not covered: Live offers no read of an arrangement clip's envelopes, so only the first envelope
added to a clip shows (``has_envelopes``). Track automation is not part of a clip.
"""

import collections
import secrets

from .core import Invalid, log_failure
from .dom_clips import clip_row
from .dom_common import Refused, _same, position_of, require, run_writes
from .dom_notes import FIELDS, _apply, _spec, wide

MAX_RECEIPTS = 16
CONTENT = (
    "name", "color_index", "muted", "start_time", "end_time", "length", "looping", "loop_start",
    "loop_end", "start_marker", "end_marker", "signature_numerator", "signature_denominator",
    "launch_mode", "launch_quantization", "legato", "velocity_amount", "has_groove",
    "has_envelopes", "groove",
)  # fmt: skip

# Fields a reversible edit may change: plain values that never move the clip or its neighbours.
RESTORABLE = (
    "name", "color_index", "muted", "signature_numerator", "signature_denominator",
    "launch_mode", "launch_quantization", "legato", "velocity_amount",
)  # fmt: skip
SPAN_EDITS = ("looping", "loop", "markers")  # request fields refused with ``reversible``
CREATED, EDITED = "created", "edited"

_RECEIPTS = collections.OrderedDict()  # token -> {"generation", "kind", "entries"}


def _content(clip, notes=None):
    """Everything compared: clip fields and every note (also outside the clip's bounds). With
    ``notes`` (the recorded count) another count is ``None``, so no note is read for it."""
    raw = wide(clip)
    if notes is not None and len(raw) != notes:
        return None
    # Live may reject reading an absent groove. An assigned groove must be readable,
    # since two different pool entries can share the same name and has_groove flag.
    groove = clip.groove if getattr(clip, "has_groove", False) else None
    fields = tuple(groove if name == "groove" else getattr(clip, name, None) for name in CONTENT)
    return fields, tuple(sorted(tuple(getattr(n, f) for f in FIELDS) for n in raw))


def record(ctx, made):
    """Receipt for ``made`` (``(track, clip)`` pairs, just written). Never raises: the writes
    happened, so a failure here only means there is no receipt."""
    if not made:
        return {"receipt": None, "clips": 0, "reason": "no clip was created"}
    try:
        entries = [
            {"index": i, "track": track, "clip": clip, "content": _content(clip)}
            for i, (track, clip) in enumerate(made)
        ]
    except Exception as exc:  # noqa: BLE001 - after the writes
        log_failure("rollback receipt", exc)
        return {"receipt": None, "clips": 0, "reason": "the new clips could not be read back"}
    return _store(ctx, CREATED, entries)


def _store(ctx, kind, entries):
    generation = ctx.safety.generation
    for token in [k for k, r in _RECEIPTS.items() if r["generation"] != generation]:
        # Entries of another Set hold dead objects; keep the token so its refusal stays exact.
        _RECEIPTS[token]["entries"] = []
    token = secrets.token_hex(8)
    _RECEIPTS[token] = {"generation": generation, "kind": kind, "entries": entries}
    while len(_RECEIPTS) > MAX_RECEIPTS:
        _RECEIPTS.popitem(last=False)
    return {"receipt": token, "clips": len(entries), "generation": generation}


def before_edit(resolved, where, item=None):
    """Pass 1 of a reversible edit: refuse what a revert could not restore, else the entry with
    the clip's content now. ``record_edits`` completes it after the writes."""
    track = resolved.nodes.get("track")
    if resolved.path[-1][0] != "arr_clip" or any(n[0] == "take_lane" for n in resolved.path):
        raise Invalid(f"{where}: reversible needs a clip on a track's main arrangement lane")
    clip = resolved.obj
    if track is None or not getattr(clip, "is_midi_clip", False):
        raise Invalid(f"{where}: reversible is only supported for MIDI clips")
    span = [f for f in SPAN_EDITS if (item or {}).get(f) is not None]
    if span:
        raise Invalid(f"{where}: {span} cannot be reversible (may change the clip's span)")
    try:
        return {"track": track, "clip": clip, "before": _content(clip)}
    except Exception as exc:  # noqa: BLE001 - nothing was written yet
        log_failure("rollback snapshot", exc)
        raise Invalid(f"{where}: the clip cannot be read, so it cannot be reversible") from None


def record_edits(ctx, touched):
    """Receipt for the ``before_edit`` entries whose write began (once per clip, the earliest
    snapshot). Never raises, like ``record``."""
    entries = []
    for e in touched:
        if not any(_same(e["clip"], k["clip"]) for k in entries):
            entries.append({**e, "index": len(entries)})
    if not entries:
        return {"receipt": None, "clips": 0, "reason": "no clip was edited"}
    try:
        for e in entries:
            e["content"] = _content(e["clip"])
            fixed = [f for f, _v in _changed_fields(e) if f not in RESTORABLE]
            if fixed:
                reason = f"the edit also changed {fixed}, which cannot be restored"
                return {"receipt": None, "clips": 0, "reason": reason}
        recreated = sum(len(_note_changes(e)[2]) for e in entries)
    except Exception as exc:  # noqa: BLE001 - after the writes
        log_failure("rollback receipt", exc)
        return {"receipt": None, "clips": 0, "reason": "the edited clips could not be read back"}
    return {**_store(ctx, EDITED, entries), "recreated_notes": recreated}


def _changed_fields(entry):
    """``[(field, value before)]`` of the clip fields the edit changed."""
    pairs = zip(CONTENT, entry["before"][0], entry["content"][0], strict=True)
    return [(name, old) for name, old, new in pairs if old != new]


def _note_changes(entry):
    """What restores the notes: ids to remove, ``{id: {field: value}}``, rows to add again."""
    old = {row[0]: row for row in entry["before"][1]}
    new = {row[0]: row for row in entry["content"][1]}
    changes = {}
    for nid in old:
        if nid in new and old[nid] != new[nid]:
            pairs = zip(FIELDS, old[nid], new[nid], strict=True)
            changes[nid] = {f: a for f, a, b in pairs if a != b}
    gone = [row[1:] for nid, row in old.items() if nid not in new]
    again = [dict(zip(FIELDS[1:], row, strict=True)) for row in gone]
    return sorted(set(new) - set(old)), changes, again


def _without_ids(content):
    return content[0], sorted(row[1:] for row in content[1])


def _receipt(ctx, p, kind=None):
    token = p.get("receipt")
    found = _RECEIPTS.get(token) if isinstance(token, str) else None
    if found is None:
        raise Refused("unknown_receipt", "unknown, used or dropped rollback receipt")
    if found["generation"] != ctx.safety.generation:
        raise Refused("stale_generation", "the receipt belongs to a Set that is no longer open")
    if kind is not None and found["kind"] != kind:
        raise Refused("wrong_receipt", f"that receipt covers {found['kind']} clips, not {kind}")
    return token, found


def _present(ctx, entry):
    """The clip is still the same object on the same, still existing track."""
    return any(_same(t, entry["track"]) for t in ctx.song.tracks) and any(
        _same(c, entry["clip"]) for c in entry["track"].arrangement_clips
    )


def _state(ctx, entry):
    if entry.get("unverified"):
        return "unreadable"
    try:
        if not _present(ctx, entry):
            return "missing"  # deleted, or replaced by another clip
        same = _content(entry["clip"], len(entry["content"][1])) == entry["content"]
        return "unchanged" if same else "changed"
    except Exception as exc:  # noqa: BLE001 - unreadable is never deletable
        log_failure("rollback check", exc)
        return "unreadable"


def preview_created_arrangement_clips(ctx, p):
    """What a revert of ``receipt`` would delete or restore now; changes nothing."""
    _token, receipt = _receipt(ctx, p)
    rows = []
    for entry in receipt["entries"]:
        row = {"index": entry["index"], "state": _state(ctx, entry)}
        if row["state"] in ("unchanged", "changed"):
            row["track"] = position_of(ctx.song.tracks, entry["track"])
            row["notes"] = len(wide(entry["clip"]))
            row.update(clip_row(entry["clip"]))
            if receipt["kind"] == EDITED:
                row["restores"] = {
                    "fields": dict(_changed_fields(entry)),
                    "notes": len(entry["before"][1]),
                    "recreated_notes": len(_note_changes(entry)[2]),
                }
        rows.append(row)
    return {
        "kind": receipt["kind"],
        "revertible": all(r["state"] == "unchanged" for r in rows),
        "clips": rows,
        "generation": receipt["generation"],
    }


def delete_created_arrangement_clips(ctx, p, _t):
    """Delete exactly the clips of ``receipt``, all still unmodified (else nothing is)."""
    token, receipt = _receipt(ctx, p, CREATED)
    entries = receipt["entries"]
    for entry in entries:
        require(ctx, "arrangement.delete_clip", ((entry["track"], "delete_clip"),))
    _refuse_changed(ctx, entries)

    def write(entry):
        _refuse_changed(ctx, [entry])  # an earlier delete must not have touched it
        entry["track"].delete_clip(entry["clip"])
        if _present(ctx, entry):
            raise RuntimeError("the clip is still there")
        return {"index": entry["index"], "deleted": True}

    out = run_writes(entries, write)
    left = [e for e in entries if _state(ctx, e) != "missing"]
    if left:
        receipt["entries"] = left  # the same receipt still covers them, under the same checks
    else:
        _RECEIPTS.pop(token, None)
    out["remaining"] = len(left)
    return out


def restore_edited_arrangement_clips(ctx, p, _t):
    """Put the clips of an edit ``receipt`` back as they were before that edit, all still as the
    edit left them (else nothing is written)."""
    token, receipt = _receipt(ctx, p, EDITED)
    entries = receipt["entries"]
    _refuse_changed(ctx, entries)
    plans = []
    for entry in entries:
        removed, changes, again = _note_changes(entry)
        spec = _spec() if again else None  # refuses before the first write
        plans.append((entry, removed, changes, tuple(spec(**row) for row in again)))
    done = []

    def write(plan):
        entry, removed, changes, again = plan
        _refuse_changed(ctx, [entry])  # an earlier restore must not have touched it
        clip = entry["clip"]
        try:
            for name, value in _changed_fields(entry):
                setattr(clip, name, value)
            # The edit's additions go first, so nothing restored meets an overlapping note.
            if removed:
                clip.remove_notes_by_id(tuple(removed))
            if changes:
                _apply(clip, changes)
            if again:
                clip.add_new_notes(again)
            if _without_ids(_content(clip)) != _without_ids(entry["before"]):
                raise RuntimeError("the clip does not read back as it was before the edit")
        except Exception:
            # Same main-thread call: what the clip holds now is our own doing, so the receipt
            # follows it and can be tried again.
            try:
                entry["content"] = _content(clip)
            except Exception as read_error:  # noqa: BLE001 - keep the original write failure
                entry["unverified"] = True
                log_failure("restore snapshot unavailable", read_error)
            raise
        done.append(entry)
        row = {"index": entry["index"], "restored": True, "recreated_notes": len(again)}
        return {**row, **clip_row(clip)}

    out = run_writes(plans, write)
    left = [e for e in entries if not any(e is d for d in done)]
    if left:
        receipt["entries"] = left
    else:
        _RECEIPTS.pop(token, None)
    out["remaining"] = len(left)
    return out


def _refuse_changed(ctx, entries):
    states = [(e["index"], _state(ctx, e)) for e in entries]
    bad = [f"clip {i} {state}" for i, state in states if state != "unchanged"]
    if bad:
        raise Refused(
            "target_changed",
            "changed since that call, nothing reverted: " + ", ".join(bad),
        )
