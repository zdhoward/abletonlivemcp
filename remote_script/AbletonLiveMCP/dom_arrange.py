"""Moving, resizing, splitting and copying Arrangement clips.

Live has one call for all of it: ``Track.duplicate_clip_to_arrangement`` also takes an Arrangement
clip, of any track, and lands on top of what is there: a clip under the copy is trimmed or cut in
two with its content in place, as when a person drops one clip on another (measured on 12.4.17).
So a part of a clip is made by covering the rest of a copy of it, parked past the track's last
clip, and Live works out the markers of looped, unlooped, MIDI and audio clips alike.

Nothing of the user's is ever covered: a destination must be free, except for the clip being moved
or split itself. Track automation belongs to the timeline and stays where it is. Clip envelopes do
not survive a copy when the track has a device, so a move or split of a clip with any refuses.
"""

import math

from . import created_ledger
from .core import Invalid
from .dom_arrangement import MAX_TIME, _sorted_clips
from .dom_clips import clip_row
from .dom_common import (
    SUPPORTED,
    WRITE,
    Refused,
    _number,
    _same,
    has_arrangement_clips,
    position_of,
    require,
    two_pass,
)

CAPABILITIES = {
    "arrangement.move": (SUPPORTED, "duplicate_clip_to_arrangement with an arrangement clip"),
    "arrangement.resize": (SUPPORTED, "loop_end with looping off, then looping back on"),
    "arrangement.split": (SUPPORTED, "a copy of the right part laid over the clip"),
    "arrangement.copy": (SUPPORTED, "duplicate_clip_to_arrangement across tracks"),
}

EPS = 1e-3  # an unwarped clip counts in seconds, so its end is not exact in beats
MAX_PIECES = 128  # clips one call creates
MAX_TIMES = 64
COPY = "duplicate_clip_to_arrangement"


def _near(a, b):
    return abs(a - b) <= EPS


def _length(clip):
    return clip.end_time - clip.start_time


def _copy(track, clip, at):
    """The new clip at ``at``; whatever lies under it is trimmed by Live."""
    made = track.duplicate_clip_to_arrangement(clip, at)
    if made is None:  # older Live returns nothing
        made = _at(track, at)
    if not (_near(made.start_time, at) and _near(_length(made), _length(clip))):
        raise RuntimeError(f"Live put the copy at {made.start_time:g}-{made.end_time:g}")
    return made


def _at(track, start):
    found = [c for c in track.arrangement_clips if _near(c.start_time, start)]
    if len(found) != 1:
        raise RuntimeError(f"no single clip at beat {start:g}")
    return found[0]


def _parking(track, *ends):
    last = max([c.end_time for c in track.arrangement_clips] + [float(e) for e in ends] + [0.0])
    return math.ceil(last / 4.0) * 4.0 + 4.0


def _place(track, clip, cut, at, *ends):
    """Beats ``cut`` of ``clip`` (counted from its start) as a new clip on ``track`` at ``at``."""
    size = _length(clip)
    if cut[0] <= EPS and cut[1] >= size - EPS:
        return _copy(track, clip, at)
    parked_at = _parking(track, at + size, *ends) + size
    edge = [parked_at, parked_at + size]
    try:
        _copy(track, clip, parked_at)
        if cut[0] > EPS:
            track.delete_clip(_copy(track, clip, parked_at + cut[0] - size))
            edge[0] = parked_at + cut[0]
        if cut[1] < size - EPS:
            track.delete_clip(_copy(track, clip, parked_at + cut[1]))
            edge[1] = parked_at + cut[1]
        part = _at(track, edge[0])
        if not _near(part.end_time, edge[1]):
            raise RuntimeError("Live did not trim the copy as expected")
        return _copy(track, part, at)
    finally:
        for left in [c for c in track.arrangement_clips if c.start_time >= parked_at - size - EPS]:
            track.delete_clip(left)


def _end(clip, tempo, end):
    """Set the clip's end on the timeline; its loop stays as it was."""
    looping, was, warped = clip.looping, clip.end_time, peek_warping(clip)
    unit = 1.0 if warped else 60.0 / tempo  # an unwarped clip counts in seconds
    inside = clip.loop_start + (end - clip.start_time) * unit
    if looping:
        clip.looping = False
    try:
        clip.loop_end = inside
    finally:
        if looping:
            clip.looping = True
    # Live updates end_time of an unwarped clip only after the call
    if not _near(clip.end_time if warped else clip.loop_end, end if warped else inside):
        raise RuntimeError(
            f"Live ended the clip at beat {clip.end_time:g}, not {end:g} (it was {was:g})"
        )


def peek_warping(clip):
    return not clip.is_audio_clip or bool(clip.warping)


class _Layout:
    """The timeline as the call's earlier edits will leave it, to check each later one."""

    def __init__(self):
        self.tracks = []  # [(track, [[clip or None, start, end], ...])]

    def rows(self, track):
        for known, rows in self.tracks:
            if _same(known, track):
                return rows
        if not has_arrangement_clips(track):
            raise Invalid("a group track cannot hold arrangement clips; use a member track")
        rows = [[c, c.start_time, c.end_time] for c in track.arrangement_clips]
        self.tracks.append((track, rows))
        return rows

    def row(self, track, clip):
        return next(r for r in self.rows(track) if r[0] is not None and _same(r[0], clip))

    def free(self, track, start, end, where, but=None):
        if start < 0 or end > MAX_TIME:
            raise Invalid(f"{where}: beats {start:g}-{end:g} are outside the timeline")
        for row in self.rows(track):
            if row is not but and row[1] < end - EPS and row[2] > start + EPS:
                raise Refused(
                    "overlap",
                    f"{where}: beats {start:g}-{end:g} of track {track.name!r} already hold a clip "
                    f"at {row[1]:g}-{row[2]:g}; nothing is overwritten",
                )


def _suits(track, clip, where):
    if getattr(track, "is_frozen", False):
        raise Invalid(f"{where}: track {track.name!r} is frozen")
    if bool(track.has_midi_input) != bool(clip.is_midi_clip):
        kind = "MIDI" if clip.is_midi_clip else "audio"
        raise Invalid(f"{where}: {track.name!r} cannot hold {kind} clips")


def _still(song):
    if song.record_mode:
        raise Refused("recording_active", "Arrangement Record is on")


def _result(song, track, clip):
    return {
        "track": position_of(song.tracks, track),
        "arrangement": position_of(_sorted_clips(track), clip),
        **clip_row(clip),
    }


OPS = ("move_to", "to_track", "end_at", "split_at")


def arrange_clips(ctx, p, t):
    """``targets``: an ``arr_clip`` reference each, with ``move_to`` and/or ``to`` (a track
    reference), or ``end_at``, or ``split_at``. They run in order."""
    song, layout, resolved = ctx.song, _Layout(), t["targets"]
    destinations = iter(t.get("to_tracks") or [])
    _still(song)
    cuts = []

    def validate(i, item):
        where, node = f"targets[{i}]", resolved[i]
        if node.path[-1][0] != "arr_clip" or any(n[0] == "take_lane" for n in node.path):
            raise Invalid(f"{where}: must be a clip of the track itself, not of a take lane")
        clip, track = node.obj, next(n[1] for n in node.path if n[0] == "track")
        other = item.get("other_track", False)
        given = [k for k in ("move_to", "end_at", "split_at") if item.get(k) is not None]
        if other and not given:
            given = ["move_to"]
        if len(given) != 1 or (other and given != ["move_to"]):
            raise Invalid(f"{where}: give one of move_to (and to_track), end_at or split_at")
        op, row = given[0], layout.row(track, clip)
        if any(_same(clip, c) for c in cuts):
            raise Invalid(f"{where}: this clip was split earlier in the call; use two calls")
        start, end = row[1], row[2]
        _suits(track, clip, where)
        if op != "end_at" and clip.has_envelopes:
            raise Refused(
                "clip_envelopes",
                f"{where}: {clip.name!r} has clip envelopes, which Live drops here; move or split "
                "it in Live",
            )
        if op == "split_at":
            require(ctx, "arrangement.split", ((track, COPY),))
            at = float(_number(item["split_at"], f"{where}.split_at", 0, MAX_TIME))
            if not start + EPS < at < end - EPS:
                raise Invalid(f"{where}: split_at must lie inside the clip ({start:g}-{end:g})")
            row[2] = at
            layout.rows(track).append([None, at, end])
            cuts.append(clip)
            return op, track, clip, at, None
        if op == "end_at":
            require(ctx, "arrangement.resize", ((clip, "loop_end"),))
            at = float(_number(item["end_at"], f"{where}.end_at", 0, MAX_TIME))
            if at <= start + EPS:
                raise Invalid(f"{where}: end_at must be after the clip's start ({start:g})")
            layout.free(track, start, at, where, but=row)
            row[2] = at
            return op, track, clip, at, None
        target = next(destinations).obj if other else track
        require(ctx, "arrangement.move", ((target, COPY), (track, "delete_clip")))
        _suits(target, clip, where)
        at = item.get("move_to")
        at = start if at is None else float(_number(at, f"{where}.move_to", 0, MAX_TIME))
        if target == track and _near(at, start):
            raise Invalid(f"{where}: the clip is already there")
        layout.free(target, at, at + end - start, where, but=row)
        layout.rows(track).remove(row)
        layout.rows(target).append([clip, at, at + end - start])
        return op, track, clip, at, target

    def write(e):
        op, track, clip, at, target = e
        if op == "end_at":
            _end(clip, float(song.tempo), at)
            size = at - clip.start_time  # Live's own end_time can still be the old one here
            return {
                "op": "resized",
                **_result(song, track, clip),
                "end": at,
                "arrangement_length": size,
            }
        if op == "split_at":
            right = _place(track, clip, (at - clip.start_time, _length(clip)), at)
            created_ledger.add(ctx, created_ledger.CLIP, right, track)
            if not _near(clip.end_time, at):
                raise RuntimeError(f"the left part ends at beat {clip.end_time:g}, not {at:g}")
            left, right = _result(song, track, clip), _result(song, track, right)
            return {"op": "split", **left, "right": right}
        was = (clip.start_time, clip.end_time)
        if target == track and at < was[1] - EPS and at + _length(clip) > was[0] + EPS:
            parked = _copy(track, clip, _parking(track, at + _length(clip)))
            track.delete_clip(clip)  # its content is safe in the parked copy
            moved = _copy(track, parked, at)
            track.delete_clip(parked)
        else:
            moved = _copy(target, clip, at)
            track.delete_clip(clip)
        return {"op": "moved", "was": list(was), **_result(song, target, moved)}

    return two_pass(p.get("targets"), validate, write)


def copy_arrangement(ctx, p, t):
    """Beats ``start``..``end`` of the ``targets`` tracks again at ``to``, ``times`` times in a
    row. Clips over an edge are cut there. ``to_track``: one source track onto another."""
    song, layout = ctx.song, _Layout()
    _still(song)
    start = float(_number(p.get("start"), "start", 0, MAX_TIME))
    end = float(_number(p.get("end"), "end", 0, MAX_TIME))
    to = float(_number(p.get("to"), "to", 0, MAX_TIME))
    times = _number(p.get("times", 1), "times", 1, MAX_TIMES)
    if end <= start + EPS or times != int(times):
        raise Invalid("'end' must be after 'start' and 'times' a whole number")
    others = t.get("to_tracks") or []
    if others and (len(others) != 1 or len(t["targets"]) != 1):
        raise Invalid("'to_track' needs exactly one source track")
    pieces = []
    for i, node in enumerate(t["targets"]):
        where, track = f"targets[{i}]", node.obj
        if node.path[-1][0] != "track":
            raise Invalid(f"{where}: must be a regular track")
        target = others[0].obj if others else track
        require(ctx, "arrangement.copy", ((target, COPY), (target, "delete_clip")))
        found = [r for r in list(layout.rows(track)) if r[1] < end - EPS and r[2] > start + EPS]
        for clip, first, last in sorted(found, key=lambda r: r[1]):
            _suits(target, clip, where)
            cut = (max(start, first) - first, min(end, last) - first)
            for n in range(int(times)):
                at = to + n * (end - start) + first + cut[0] - start
                pieces.append((target, clip, cut, at, where))
    if not pieces:
        raise Invalid("no clip lies in that range on those tracks")
    if len(pieces) > MAX_PIECES:
        raise Invalid(f"that is {len(pieces)} clips; one call makes at most {MAX_PIECES}")
    for target, _clip, cut, at, where in pieces:
        layout.free(target, at, at + cut[1] - cut[0], where)
        layout.rows(target).append([None, at, at + cut[1] - cut[0]])
    final = max(at + cut[1] - cut[0] for _t, _c, cut, at, _w in pieces)

    def write(piece):
        target, clip, cut, at, _where = piece
        new = _place(target, clip, cut, at, final)
        created_ledger.add(ctx, created_ledger.CLIP, new, target)
        row = _result(song, target, new)
        if clip.has_envelopes and not new.has_envelopes:
            row["clip_envelopes_lost"] = True
        return row

    return two_pass(pieces, lambda _i, piece: piece, write)


METHODS = {
    "arrange_clips": (
        arrange_clips, WRITE, (("targets", "ref", "any"), ("to_tracks", "ref", "track")),
    ),
    "copy_arrangement": (
        copy_arrangement, WRITE, (("targets", "ref", "track"), ("to_tracks", "ref", "track")),
    ),
}  # fmt: skip
