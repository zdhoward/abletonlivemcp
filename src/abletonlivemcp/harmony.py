"""Read harmony from MIDI notes: key, chords, notes outside the key, clashes and shared register.
Pure functions, no Live.

A part note is ``{"track", "pitch", "start", "end"}`` in beats on one shared timeline.
"""

from __future__ import annotations

import math
from collections import defaultdict
from itertools import combinations

from .errors import Invalid
from .theory import QUALITIES, SCALES, Key, class_name, pitch_name

MAX_NOTES = 12000  # after loops are written out
LIST = 40  # rows per list in a reply
CHORD_ROWS = 128
MIN_OVERLAP = 0.1  # beats two notes must share to count as a clash

# How strongly each scale degree belongs to a major or minor key (Krumhansl and Kessler, 1982).
_PROFILES = {
    "major": (6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88),
    "minor": (6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17),
}
_VARIANTS = {
    "major": ("lydian", "mixolydian"),
    "minor": ("dorian", "phrygian", "harmonic minor", "melodic minor"),
}
# Simple shapes first: on an equal score the earlier one wins.
_SHAPES = ("", "m", "5", "dim", "aug", "sus4", "sus2", "7", "maj7", "m7", "m7b5", "dim7", "mMaj7")
_SHAPES += ("9", "maj9", "m9", "add9", "madd9")


def unroll(notes: list[dict], clip: dict, track, length: float | None = None) -> list[dict]:
    """Place a clip's notes where they sound. ``clip`` has ``at`` (timeline beat of the clip's
    start), ``start``, ``end``, ``loop`` ([start, end]) and ``looping``. ``length`` is how long
    the clip plays; None means one pass."""
    first, (loop_start, loop_end) = clip["start"], clip["loop"]
    loops = clip["looping"] and loop_end > loop_start and first < loop_end
    end = loop_end if loops else clip["end"]
    if length is None:
        length = end - first
    sounding = [n for n in notes if not n.get("mute")]
    out: list[dict] = []
    position, source = 0.0, first
    while position < length - 1e-6:
        size = min(end - source, length - position)
        if size <= 0:
            break
        for n in sounding:
            offset = n["start_time"] - source
            if -1e-6 <= offset < size - 1e-6:
                at = clip["at"] + position + offset
                stop = clip["at"] + position + min(offset + n["duration"], size)
                out.append({"track": track, "pitch": n["pitch"], "start": at, "end": stop})
        if len(out) > MAX_NOTES:
            raise Invalid(f"more than {MAX_NOTES} notes once loops are written out; use fewer")
        if not loops:
            break
        position, source = position + size, loop_start
    return out


def window(notes: list[dict], start: float, end: float) -> list[dict]:
    """The parts of ``notes`` that sound inside [start, end)."""
    return [
        {**n, "start": max(n["start"], start), "end": min(n["end"], end)}
        for n in notes
        if n["start"] < end - 1e-6 and n["end"] > start + 1e-6
    ]


def _weights(notes: list[dict]) -> list[float]:
    weights = [0.0] * 12
    for n in notes:
        weights[n["pitch"] % 12] += n["end"] - n["start"]
    return weights


def _correlation(a, b) -> float:
    ma, mb = sum(a) / 12, sum(b) / 12
    top = sum((x - ma) * (y - mb) for x, y in zip(a, b, strict=True))
    size = math.sqrt(sum((x - ma) ** 2 for x in a) * sum((y - mb) ** 2 for y in b))
    return top / size if size else 0.0


def _inside(weights, key: Key) -> float:
    return sum(weights[c] for c in key.classes) / (sum(weights) or 1.0)


def estimate_key(notes: list[dict]) -> dict:
    """The best key, its confidence 0..1 (how far it beats the runner-up, lower when few
    different notes are used), the share of note time inside it, and the top three."""
    weights = _weights(notes)
    ranked = sorted(
        (
            (_correlation(weights, [profile[(c - tonic) % 12] for c in range(12)]), tonic, mode)
            for mode, profile in _PROFILES.items()
            for tonic in range(12)
        ),
        key=lambda row: (-row[0], row[2], row[1]),
    )
    score, tonic, mode = ranked[0]
    key = Key(tonic, mode)
    for scale in _VARIANTS[mode]:  # another scale on the same note, only when it clearly fits
        if _inside(weights, Key(tonic, scale)) > _inside(weights, key) + 0.02:
            key = Key(tonic, scale)
    variety = min(1.0, sum(w > 0 for w in weights) / 5)
    confidence = max(0.0, min(1.0, (score - ranked[1][0]) / 0.2)) * variety
    return {
        "key": key,
        "confidence": round(confidence, 2),
        "candidates": [
            {"key": Key(t, m).name, "score": round(s, 3)} for s, t, m in ranked[:3]
        ],
    }


def name_chord(notes: list[dict], flats: bool = False) -> str | None:
    """The chord symbol that best explains the notes, or None when nothing fits well."""
    weights = _weights(notes)
    total = sum(weights)
    if not total:
        return None
    share = [w / total for w in weights]
    present = {c for c in range(12) if share[c] >= 0.08}
    if len(present) < 2:
        return None
    bass = min(n["pitch"] for n in notes if n["pitch"] % 12 in present) % 12
    best = None
    for shape in _SHAPES:
        for root in range(12):
            tones = {(root + t) % 12 for t in QUALITIES[shape]}
            inside = sum(share[c] for c in tones)
            missing = len(tones - present) / len(tones)
            score = 2 * inside - 1 - 0.5 * missing + 0.05 * (root == bass)
            if best is None or score > best[0] + 1e-9:
                best = (score, root, shape)
    score, root, shape = best
    if score < 0.5:
        return None
    slash = "" if root == bass else f"/{class_name(bass, flats)}"
    return f"{class_name(root, flats)}{shape}{slash}"


def chord_rows(notes: list[dict], start: float, end: float, size: float, flats: bool) -> list[dict]:
    """One chord per ``size`` beats; equal neighbours are joined, silence is left out."""
    rows: list[dict] = []
    for i in range(math.floor(start / size + 1e-9), math.ceil(end / size - 1e-9)):
        at, until = max(start, i * size), min(end, (i + 1) * size)
        part = window(notes, at, until)
        if not part:
            continue
        names = [class_name(c, flats) for c in sorted({n["pitch"] % 12 for n in part})]
        chord = name_chord(part, flats)
        last = rows[-1] if rows else None
        if last and abs(last["start"] + last["beats"] - at) < 1e-6 and last["chord"] == chord:
            if chord is not None or last["notes"] == names:
                last["beats"] = round(until - last["start"], 6)
                last["notes"] = sorted({*last["notes"], *names})
                continue
        rows.append(
            {"start": round(at, 6), "beats": round(until - at, 6), "chord": chord, "notes": names}
        )
    return rows


def outside(notes: list[dict], key: Key) -> dict:
    """Notes that are not in the key, grouped by track and pitch, longest first."""
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for n in notes:
        if n["pitch"] % 12 not in key.classes:
            groups[n["track"], n["pitch"]].append(n)
    rows = [
        {
            "track": track,
            "note": pitch_name(pitch, key.flats),
            "pitch": pitch,
            "count": len(found),
            "beats": round(sum(n["end"] - n["start"] for n in found), 3),
            "first": round(min(n["start"] for n in found), 6),
        }
        for (track, pitch), found in groups.items()
    ]
    rows.sort(key=lambda r: (-r["beats"], str(r["track"]), r["pitch"]))
    return {"total": sum(r["count"] for r in rows), "rows": rows[:LIST]}


def clashes(notes: list[dict], flats: bool) -> dict:
    """Notes of two tracks that sound together a semitone (or minor ninth) or a tritone apart,
    octaves included. Major sevenths are not counted."""
    groups: dict[tuple, list[tuple[float, float]]] = defaultdict(list)
    active: list[dict] = []
    for n in sorted(notes, key=lambda n: n["start"]):
        active = [a for a in active if a["end"] > n["start"]]
        for a in active:
            if a["track"] == n["track"]:
                continue
            shared = min(a["end"], n["end"]) - n["start"]
            low, high = sorted((a, n), key=lambda x: x["pitch"])
            kind = {1: "semitone", 6: "tritone"}.get((high["pitch"] - low["pitch"]) % 12)
            if kind and shared >= MIN_OVERLAP - 1e-9:
                where = (low["track"], low["pitch"], high["track"], high["pitch"], kind)
                groups[where].append((n["start"], shared))
        active.append(n)
    rows = [
        {
            "interval": kind,
            "low": {"track": low_track, "note": pitch_name(low, flats)},
            "high": {"track": high_track, "note": pitch_name(high, flats)},
            "count": len(hits),
            "beats": round(sum(s for _, s in hits), 3),
            "first": round(min(at for at, _ in hits), 6),
        }
        for (low_track, low, high_track, high, kind), hits in groups.items()
    ]
    rows.sort(key=lambda r: (r["interval"], -r["beats"], r["first"]))
    return {"total": sum(r["count"] for r in rows), "rows": rows[:LIST]}


def registers(notes: list[dict], flats: bool) -> dict:
    """Each track's lowest and highest note, and how much note time each pair of tracks spends in
    the range they share."""
    parts: dict = defaultdict(list)
    for n in notes:
        parts[n["track"]].append(n)
    span = {t: (min(n["pitch"] for n in p), max(n["pitch"] for n in p)) for t, p in parts.items()}
    tracks = [
        {"track": t, "low": pitch_name(lo, flats), "high": pitch_name(hi, flats)}
        for t, (lo, hi) in span.items()
    ]
    shared = []
    for a, b in combinations(parts, 2):
        low, high = max(span[a][0], span[b][0]), min(span[a][1], span[b][1])
        if low > high:
            continue
        both = parts[a] + parts[b]
        inside = sum(n["end"] - n["start"] for n in both if low <= n["pitch"] <= high)
        share = inside / sum(n["end"] - n["start"] for n in both)
        row = {"tracks": [a, b], "low": pitch_name(low, flats), "high": pitch_name(high, flats)}
        shared.append({**row, "share": round(share, 2)})
    shared.sort(key=lambda r: -r["share"])
    return {"tracks": tracks, "shared": shared[:LIST]}


def analyze(
    notes: list[dict], start: float, end: float, segment: float, key: Key | None = None
) -> dict:
    """The full report for the notes that sound in [start, end)."""
    notes = window(notes, start, end)
    if not notes:
        raise Invalid("no unmuted notes sound in that range")
    found = estimate_key(notes)
    best = found.pop("key")
    use = key or best
    rows = chord_rows(notes, start, end, segment, use.flats)
    return {
        "range": [round(start, 6), round(end, 6)],
        "key": {
            "estimate": best.name,
            **found,
            "used": use.name,
            "scale_notes": [class_name(use.tonic + s, use.flats) for s in SCALES[use.scale]],
            "share_in_key": round(_inside(_weights(notes), use), 3),
        },
        "chords": rows[:CHORD_ROWS],
        "chords_truncated": len(rows) > CHORD_ROWS,
        "outside_key": outside(notes, use),
        "clashes": clashes(notes, use.flats),
        "registers": registers(notes, use.flats),
    }
