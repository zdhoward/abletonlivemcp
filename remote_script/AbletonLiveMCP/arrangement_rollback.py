"""Scoped rollback of the MIDI arrangement clips one ``create_arrangement_clips`` call made.

A creation with ``reversible: true`` leaves a receipt here: the exact clip objects it made and
what each held right after the call. The receipt only ever authorizes deleting those objects, and
only while every one is still the same object on the same track with the same content. One changed,
replaced or missing clip refuses the whole revert before anything is deleted. ``Song.undo`` is
never used: it would also revert whatever a person did since.

Receipts live in memory, for the open Set only (a new safety generation voids them); the oldest is
dropped past ``MAX_RECEIPTS``. Clients hold a random token. ``dom_arrangement.METHODS`` declares
the handlers; the ``delete_`` name makes the write gate require the ``delete`` permission.

Not covered: Live offers no read of an arrangement clip's envelopes, so only the first envelope
added to a clip shows (``has_envelopes``). Track automation is not part of a clip.
"""

import collections
import secrets

from .core import log_failure
from .dom_clips import clip_row
from .dom_common import Refused, _same, position_of, require, run_writes
from .dom_notes import FIELDS, wide

MAX_RECEIPTS = 16
CONTENT = (
    "name", "color_index", "muted", "start_time", "end_time", "length", "looping", "loop_start",
    "loop_end", "start_marker", "end_marker", "signature_numerator", "signature_denominator",
    "launch_mode", "launch_quantization", "legato", "velocity_amount", "has_groove",
    "has_envelopes",
)  # fmt: skip

_RECEIPTS = collections.OrderedDict()  # token -> {"generation", "entries"}


def _content(clip, notes=None):
    """Everything compared: clip fields and every note (also outside the clip's bounds). With
    ``notes`` (the recorded count) another count is ``None``, so no note is read for it."""
    raw = wide(clip)
    if notes is not None and len(raw) != notes:
        return None
    fields = tuple(getattr(clip, name, None) for name in CONTENT)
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
    generation = ctx.safety.generation
    for token in [k for k, r in _RECEIPTS.items() if r["generation"] != generation]:
        # Entries of another Set hold dead objects; keep the token so its refusal stays exact.
        _RECEIPTS[token]["entries"] = []
    token = secrets.token_hex(8)
    _RECEIPTS[token] = {"generation": generation, "entries": entries}
    while len(_RECEIPTS) > MAX_RECEIPTS:
        _RECEIPTS.popitem(last=False)
    return {"receipt": token, "clips": len(entries), "generation": generation}


def _receipt(ctx, p):
    token = p.get("receipt")
    found = _RECEIPTS.get(token) if isinstance(token, str) else None
    if found is None:
        raise Refused("unknown_receipt", "unknown, used or dropped rollback receipt")
    if found["generation"] != ctx.safety.generation:
        raise Refused("stale_generation", "the receipt belongs to a Set that is no longer open")
    return token, found


def _present(ctx, entry):
    """The clip is still the same object on the same, still existing track."""
    return any(_same(t, entry["track"]) for t in ctx.song.tracks) and any(
        _same(c, entry["clip"]) for c in entry["track"].arrangement_clips
    )


def _state(ctx, entry):
    try:
        if not _present(ctx, entry):
            return "missing"  # deleted, or replaced by another clip
        same = _content(entry["clip"], len(entry["content"][1])) == entry["content"]
        return "unchanged" if same else "changed"
    except Exception as exc:  # noqa: BLE001 - unreadable is never deletable
        log_failure("rollback check", exc)
        return "unreadable"


def preview_created_arrangement_clips(ctx, p):
    """What a revert of ``receipt`` would delete now; changes nothing."""
    _token, receipt = _receipt(ctx, p)
    rows = []
    for entry in receipt["entries"]:
        row = {"index": entry["index"], "state": _state(ctx, entry)}
        if row["state"] in ("unchanged", "changed"):
            row["track"] = position_of(ctx.song.tracks, entry["track"])
            row["notes"] = len(wide(entry["clip"]))
            row.update(clip_row(entry["clip"]))
        rows.append(row)
    return {
        "revertible": all(r["state"] == "unchanged" for r in rows),
        "clips": rows,
        "generation": receipt["generation"],
    }


def delete_created_arrangement_clips(ctx, p, _t):
    """Delete exactly the clips of ``receipt``, all still unmodified (else nothing is)."""
    token, receipt = _receipt(ctx, p)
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


def _refuse_changed(ctx, entries):
    states = [(e["index"], _state(ctx, e)) for e in entries]
    bad = [f"clip {i} {state}" for i, state in states if state != "unchanged"]
    if bad:
        raise Refused(
            "target_changed",
            "changed since creation, not deleted: " + ", ".join(bad),
        )
