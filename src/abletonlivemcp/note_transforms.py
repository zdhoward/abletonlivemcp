"""Change existing MIDI notes: timing, length, velocity, pitch and count. Pure functions, no Live.

A note is a dict with the clip tools' fields. Notes read from a clip keep their ``note_id``, so a
result can be written back as changes to those notes; notes a step adds have none.
"""

from __future__ import annotations

import random

from .errors import Invalid
from .theory import nearest_in, parse_key, scale_step

TOGETHER = 0.02  # notes this close in beats are one chord
SHORTEST = 1 / 64
FIELDS = (
    "pitch", "start_time", "duration", "velocity", "mute", "probability",
    "velocity_deviation", "release_velocity",
)  # fmt: skip

# What each step reads, with its default (... : required).
OPTIONS: dict[str, dict] = {
    "quantize": {"grid": 0.25, "amount": 1.0, "swing": 0.0},
    "humanize": {"timing": 0.02, "velocity": 8.0, "seed": 0},
    "strum": {"timing": 0.03, "direction": "up"},
    "ratchet": {"times": 2, "decay": 1.0},
    "legato": {},
    "staccato": {"amount": 0.5},
    "velocity": {"from_velocity": ..., "to_velocity": ..., "curve": 1.0},
    "transpose": {"semitones": None, "degrees": None, "key": None},
    "fit_scale": {"key": ...},
    "invert": {"axis": None},
    "reverse": {},
    "stretch": {"factor": ...},
    "thin": {"amount": 0.5, "seed": 0},
    "chance": {"amount": ...},
}


def transform(notes: list[dict], steps: list[dict], window: tuple | None = None) -> list[dict]:
    """Run ``steps`` in order on copies of ``notes``. ``window`` is the (start, end) that reverse
    mirrors and stretch starts from; without one they use the notes' own span."""
    notes = [dict(n) for n in notes]
    for step in steps:
        op = step["op"]
        known = OPTIONS[op]
        given = {k: v for k, v in step.items() if k != "op" and v is not None}
        extra = sorted(set(given) - set(known))
        if extra:
            uses = ", ".join(known) or "no options"
            raise Invalid(f"{op} does not use {', '.join(extra)}; it uses {uses}")
        missing = [k for k, v in known.items() if v is ... and k not in given]
        if missing:
            raise Invalid(f"{op} needs {', '.join(missing)}")
        notes.sort(key=lambda n: (n["start_time"], n["pitch"]))
        if notes:
            notes = _STEPS[op](notes, {**known, **given}, window)
    for n in notes:
        if not 0 <= n["pitch"] <= 127:
            raise Invalid(f"a note would move to pitch {n['pitch']}, outside 0..127")
        n["start_time"], n["duration"] = round(n["start_time"], 6), round(n["duration"], 6)
    return sorted(notes, key=lambda n: (n["start_time"], n["pitch"]))


def difference(before: list[dict], after: list[dict]) -> dict:
    """What to write: ``modify`` (note_id plus changed fields), ``add`` and ``remove_ids``."""
    old = {n["note_id"]: n for n in before}
    modify, add, kept = [], [], set()
    for n in after:
        if "note_id" not in n:
            add.append({f: n[f] for f in FIELDS if n.get(f) is not None})
            continue
        kept.add(n["note_id"])
        was = old[n["note_id"]]
        changed = {f: n[f] for f in FIELDS if f in n and abs(n[f] - was[f]) > 1e-6}
        if changed:
            modify.append({"note_id": n["note_id"], **changed})
    for row in [*modify, *add]:
        if row.get("start_time", 0) < 0:
            raise Invalid("a note would start before beat 0; narrow the range or change the step")
    return {"modify": modify, "add": add, "remove_ids": sorted(set(old) - kept)}


def same_pitch_overlaps(notes: list[dict]) -> int:
    """Notes that start while an earlier note of the same pitch still sounds."""
    ends: dict[int, float] = {}
    count = 0
    for n in sorted(notes, key=lambda n: n["start_time"]):
        count += n["start_time"] < ends.get(n["pitch"], float("-inf")) - 1e-6
        end = n["start_time"] + n["duration"]
        ends[n["pitch"]] = max(ends.get(n["pitch"], end), end)
    return count


def _groups(notes: list[dict]) -> list[list[dict]]:
    """Notes sorted by time, split into chords."""
    groups: list[list[dict]] = []
    for n in notes:
        if groups and n["start_time"] - groups[-1][0]["start_time"] <= TOGETHER:
            groups[-1].append(n)
        else:
            groups.append([n])
    return groups


def _span(notes, window):
    if window is not None:
        return window
    return notes[0]["start_time"], max(n["start_time"] + n["duration"] for n in notes)


def _velocity(value: float) -> float:
    return round(min(127.0, max(1.0, value)), 2)


def _quantize(notes, o, _window):
    grid = o["grid"]
    for n in notes:
        step = round(n["start_time"] / grid)
        target = step * grid + (grid * o["swing"] / 3 if step % 2 else 0)
        n["start_time"] += o["amount"] * (target - n["start_time"])
    return notes


def _humanize(notes, o, _window):
    rng = random.Random(o["seed"])
    for n in notes:
        moved = n["start_time"] + o["timing"] * (2 * rng.random() - 1)
        n["start_time"] = max(min(n["start_time"], 0.0), moved)
        n["velocity"] = _velocity(n["velocity"] + o["velocity"] * (2 * rng.random() - 1))
    return notes


def _strum(notes, o, _window):
    for i, chord in enumerate(_groups(notes)):
        down = o["direction"] == "down" or (o["direction"] == "alternate" and i % 2 == 1)
        for k, n in enumerate(sorted(chord, key=lambda n: n["pitch"], reverse=down)):
            n["start_time"] += k * o["timing"]
            n["duration"] = max(SHORTEST, n["duration"] - k * o["timing"])
    return notes


def _ratchet(notes, o, _window):
    out, times = [], o["times"]
    for n in notes:
        size = n["duration"] / times
        loud = n["velocity"]
        n["duration"] = size
        out.append(n)
        for k in range(1, times):
            copy = {f: n[f] for f in FIELDS if f in n}
            copy["start_time"] = n["start_time"] + k * size
            copy["velocity"] = _velocity(loud * o["decay"] ** k)
            out.append(copy)
    return out


def _legato(notes, _o, _window):
    groups = _groups(notes)
    for chord, following in zip(groups, groups[1:], strict=False):
        for n in chord:
            n["duration"] = following[0]["start_time"] - n["start_time"]
    return notes


def _staccato(notes, o, _window):
    for n in notes:
        n["duration"] = max(min(SHORTEST, n["duration"]), n["duration"] * o["amount"])
    return notes


def _ramp(notes, o, _window):
    first = notes[0]["start_time"]
    size = notes[-1]["start_time"] - first
    low, high = o["from_velocity"], o["to_velocity"]
    for n in notes:
        x = (n["start_time"] - first) / size if size else 0.0
        n["velocity"] = _velocity(low + (high - low) * x ** o["curve"])
    return notes


def _transpose(notes, o, _window):
    if (o["semitones"] is None) == (o["degrees"] is None):
        raise Invalid("transpose needs exactly one of semitones or degrees")
    if (o["degrees"] is None) != (o["key"] is None):
        raise Invalid("transpose uses degrees and key together")
    key = parse_key(o["key"]) if o["key"] else None
    for n in notes:
        if key is not None:
            n["pitch"] = scale_step(n["pitch"], o["degrees"], key)
        else:
            n["pitch"] += o["semitones"]
    return notes


def _fit_scale(notes, o, _window):
    classes = parse_key(o["key"]).classes
    for n in notes:
        n["pitch"] = nearest_in(n["pitch"], classes)
    return notes


def _invert(notes, o, _window):
    pitches = [n["pitch"] for n in notes]
    total = min(pitches) + max(pitches) if o["axis"] is None else 2 * o["axis"]
    for n in notes:
        n["pitch"] = total - n["pitch"]
    return notes


def _reverse(notes, _o, window):
    start, end = _span(notes, window)
    for n in notes:
        n["start_time"] = start + end - n["start_time"] - n["duration"]
    return notes


def _stretch(notes, o, window):
    start, _end = _span(notes, window)
    for n in notes:
        n["start_time"] = start + (n["start_time"] - start) * o["factor"]
        n["duration"] *= o["factor"]
    return notes


def _strength(beat: float) -> int:
    """How strong a position is in 4/4: 5 for the bar line down to 0 off the sixteenth grid."""
    for level, grid in ((5, 4), (4, 2), (3, 1), (2, 0.5), (1, 0.25)):
        if abs(beat / grid - round(beat / grid)) * grid < TOGETHER:
            return level
    return 0


def _thin(notes, o, _window):
    rng = random.Random(o["seed"])
    order = [(_strength(n["start_time"]), n["velocity"], rng.random(), i)
             for i, n in enumerate(notes)]  # fmt: skip
    gone = {row[3] for row in sorted(order)[: int(len(notes) * o["amount"] + 0.5)]}
    return [n for i, n in enumerate(notes) if i not in gone]


def _chance(notes, o, _window):
    for n in notes:
        n["probability"] = o["amount"]
    return notes


_STEPS = {
    "quantize": _quantize,
    "humanize": _humanize,
    "strum": _strum,
    "ratchet": _ratchet,
    "legato": _legato,
    "staccato": _staccato,
    "velocity": _ramp,
    "transpose": _transpose,
    "fit_scale": _fit_scale,
    "invert": _invert,
    "reverse": _reverse,
    "stretch": _stretch,
    "thin": _thin,
    "chance": _chance,
}
