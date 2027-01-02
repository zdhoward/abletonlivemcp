"""Toolset `compose`: write, change and analyse MIDI notes.

The music logic is pure and lives in ``compose``, ``note_transforms`` and ``harmony``. Only
live_transform_notes can write, through the same bridge edit as live_edit_notes.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from .. import compose, harmony, note_transforms
from ..errors import Invalid
from ..models import ClipRef, ExpectName
from ..models import _Model as Model
from ..models_clips import IDS_PER_LIST, MODS_PER_CALL, NOTES_PER_CALL, READ_PAGE
from ..server import _call, _overwrite, _read, _untrusted, clip_selector, issue_refs
from ..theory import parse_key

Text = Annotated[str, StringConstraints(min_length=1, max_length=40)]
Steps = Annotated[str, StringConstraints(min_length=1, max_length=256)]
Rate = Annotated[float, Field(ge=0.03125, le=16)]
Length = Annotated[float, Field(gt=0, le=1024)]
Beat = Annotated[float, Field(ge=-16384, le=16384)]
Velocity = Annotated[float, Field(ge=1, le=127)]
Seed = Annotated[int, Field(ge=0, le=2**31)]
Share = Annotated[float, Field(ge=0, le=1)]
Pad = Annotated[int, Field(ge=0, le=127)] | Text


class EuclidRow(Model):
    pitch: Pad
    pulses: Annotated[int, Field(ge=0, le=64)]
    steps: Annotated[int, Field(ge=1, le=64)]
    rotate: Annotated[int, Field(ge=-64, le=64)] = 0


class NoteStep(Model):
    op: Literal[
        "quantize", "humanize", "strum", "ratchet", "legato", "staccato", "velocity",
        "transpose", "fit_scale", "invert", "reverse", "stretch", "thin", "chance",
    ]  # fmt: skip
    amount: Share | None = None
    grid: Annotated[float, Field(ge=0.03125, le=16)] | None = None
    swing: Share | None = None
    timing: Annotated[float, Field(ge=0, le=1)] | None = None
    velocity: Annotated[float, Field(ge=0, le=127)] | None = None
    direction: Literal["up", "down", "alternate"] | None = None
    times: Annotated[int, Field(ge=2, le=16)] | None = None
    decay: Annotated[float, Field(ge=0.1, le=2)] | None = None
    from_velocity: Velocity | None = None
    to_velocity: Velocity | None = None
    curve: Annotated[float, Field(ge=0.1, le=10)] | None = None
    semitones: Annotated[int, Field(ge=-127, le=127)] | None = None
    degrees: Annotated[int, Field(ge=-70, le=70)] | None = None
    key: Text | None = None
    axis: Annotated[int, Field(ge=0, le=127)] | None = None
    factor: Annotated[float, Field(ge=0.05, le=20)] | None = None
    seed: Seed | None = None


def _plain(value):
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value.model_dump(exclude_none=True) if hasattr(value, "model_dump") else value


@_read
def live_compose_notes(
    kind: Literal["chords", "arp", "euclid", "drums", "bassline", "melody"],
    chords: Annotated[list[Text], Field(min_length=1, max_length=64)] | None = None,
    key: Text | None = None,
    beats_per_chord: Length | None = None,
    octave: Annotated[int, Field(ge=-2, le=8)] | None = None,
    inversion: Annotated[int, Field(ge=0, le=5)] | None = None,
    voice_leading: bool | None = None,
    rhythm: Steps | None = None,
    style: Literal[
        "up", "down", "updown", "downup", "converge", "random",
        "root", "octave", "offbeat", "reese", "rolling",
    ] | None = None,
    octaves: Annotated[int, Field(ge=1, le=4)] | None = None,
    euclid: Annotated[list[EuclidRow], Field(min_length=1, max_length=16)] | None = None,
    drums: Annotated[dict[str, Steps], Field(min_length=1, max_length=16)] | None = None,
    contour: Literal["arch", "up", "down", "wave", "flat"] | None = None,
    density: Share | None = None,
    rate: Rate | None = None,
    gate: Annotated[float, Field(ge=0.05, le=1)] | None = None,
    length: Length | None = None,
    start: Annotated[float, Field(ge=0, le=15360)] = 0,
    repeat: Annotated[int, Field(ge=1, le=64)] = 1,
    velocity: Velocity = 100,
    seed: Seed = 0,
    response_format: Literal["notes", "text"] = "notes",
) -> dict:
    """Generate up to 400 MIDI notes as rows for live_create_clips or live_edit_notes `add`.
    Writes nothing. Times are beats, C3 = 60; the same seed repeats the result.
    chords: symbols (Am7, F/A, Gsus4) or, with `key`, numerals (i, bVI, V7); "Am7:2" lasts 2 beats.
    chords/arp: inversion, voice_leading, rhythm; arp styles up..random, octaves.
    bassline: styles root, octave, offbeat, reese (held), rolling (DnB).
    euclid: even hits per row. drums: {"kick": "x...x...", "38": "....X..o"}.
    Step text, one character per `rate`: x hit, X accent, o ghost, 1-9 = 10-90% chance, - hold,
    . rest. melody: needs `key`; contour, density, length; `chords` put chord tones on beats 1, 3.
    response_format="text" lists note names to check by eye."""
    given = {
        "chords": chords, "key": key, "beats_per_chord": beats_per_chord, "octave": octave,
        "inversion": inversion, "voice_leading": voice_leading, "rhythm": rhythm, "style": style,
        "octaves": octaves, "euclid": _plain(euclid), "drums": drums, "contour": contour,
        "density": density, "rate": rate, "gate": gate, "length": length,
    }  # fmt: skip
    out = compose.compose(
        kind, given, velocity=velocity, seed=seed, start=start, repeat=repeat, limit=NOTES_PER_CALL
    )
    out = {"kind": kind, "note_count": len(out["notes"]), **out}
    if response_format == "text":
        out["lines"] = compose.lines(out.pop("notes"))
    return out


def _read_notes(clip, **window) -> list[dict]:
    """Every note row of one clip (one consistent snapshot; the bridge refuses past its scope)."""
    params = {**clip.model_dump(exclude_none=True), **window, "limit": READ_PAGE}
    page = _call("get_notes", params)
    rows = list(page["notes"])
    while page["cursor"] is not None:
        page = _call("get_notes", {**params, "cursor": page["cursor"]})
        rows += page["notes"]
    return rows


def _about(notes: list[dict]) -> dict:
    if not notes:
        return {"count": 0}
    return {
        "count": len(notes),
        "pitch": [min(n["pitch"] for n in notes), max(n["pitch"] for n in notes)],
        "time": [
            min(n["start_time"] for n in notes),
            round(max(n["start_time"] + n["duration"] for n in notes), 6),
        ],
        "velocity": [min(n["velocity"] for n in notes), max(n["velocity"] for n in notes)],
    }


def _samples(before: list[dict], parts: dict) -> list[dict]:
    old = {n["note_id"]: n for n in before}
    rows = [
        {
            "note_id": m["note_id"],
            "before": {f: old[m["note_id"]][f] for f in m if f != "note_id"},
            "after": {f: v for f, v in m.items() if f != "note_id"},
        }
        for m in parts["modify"][:6]
    ]
    rows += [{"added": {k: n[k] for k in list(n)[:4]}} for n in parts["add"][:3]]
    return rows + [{"removed": old[i]} for i in parts["remove_ids"][:3]]


@_overwrite
def live_transform_notes(
    clip: ClipRef,
    steps: Annotated[list[NoteStep], Field(min_length=1, max_length=8)],
    time_from: Beat | None = None,
    time_span: Annotated[float, Field(gt=0, le=65536)] | None = None,
    pitch_from: Annotated[int, Field(ge=0, le=127)] = 0,
    pitch_span: Annotated[int, Field(ge=1, le=128)] = 128,
    preview: bool = True,
    expect_name: ExpectName | None = None,
    reversible: bool = False,
) -> dict:
    """Transform a MIDI clip's notes (or those starting in a time/pitch range). preview=true only
    reports; false applies every step as one edit. Notes keep their ids (and MPE) except those
    ratchet adds or thin removes. One apply: at most 200 changed, 400 added, 500 removed notes.
    Steps run in order, options in brackets: quantize [grid, amount, swing 0-1, 1 = triplet],
    humanize [timing beats, velocity, seed], strum [timing per note, direction],
    ratchet [times, decay], legato, staccato [amount of length kept],
    velocity [from_velocity, to_velocity, curve], transpose [semitones, or degrees + key],
    fit_scale [key], invert [axis pitch], reverse, stretch [factor],
    thin [amount removed, weak beats first, seed], chance [amount = probability].
    reversible works like live_edit_notes."""
    if (time_from is None) != (time_span is None):
        raise Invalid("give time_from and time_span together")
    ref = issue_refs([{**clip_selector(clip), "expect_name": expect_name}])[0]
    chosen = {"pitch_from": pitch_from, "pitch_span": pitch_span}
    span = None
    if time_from is not None:
        chosen.update(time_from=time_from, time_span=time_span)
        span = (time_from, time_from + time_span)
    before = _read_notes(clip, **chosen)
    if span is not None:  # only notes that start in the range, whatever the read returns
        before = [n for n in before if span[0] <= n["start_time"] < span[1]]
    if not before:
        raise Invalid("no notes in that clip or range")
    after = note_transforms.transform(before, _plain(steps), span)
    parts = note_transforms.difference(before, after)
    counts = {"modified": len(parts["modify"]), "added": len(parts["add"])}
    counts["removed"] = len(parts["remove_ids"])
    limits = {"modified": MODS_PER_CALL, "added": NOTES_PER_CALL, "removed": IDS_PER_LIST}
    over = [f"{counts[k]} {k} (limit {n})" for k, n in limits.items() if counts[k] > n]
    blocked = None
    if over:
        blocked = f"too many notes for one edit: {', '.join(over)}; use a smaller time range"
    elif not any(counts.values()):
        blocked = "these steps change nothing"
    warnings = []
    overlaps = note_transforms.same_pitch_overlaps(after)
    if overlaps > note_transforms.same_pitch_overlaps(before):
        warnings.append(
            f"{overlaps} notes would overlap another note of the same pitch; "
            "Live may shorten or drop some"
        )
    if preview:
        return {
            "preview": True,
            "before": _about(before),
            "after": _about(after),
            "changes": counts,
            "samples": _samples(before, parts),
            "can_apply": blocked is None,
            "blocked": blocked,
            "warnings": warnings,
        }
    if blocked:
        raise Invalid(blocked)
    params = {"targets": [{"kind": ref["kind"], "ref": ref["ref"], "expect_name": expect_name}]}
    params.update({k: v for k, v in parts.items() if v})
    if reversible:
        params["reversible"] = True
    # A bridge predating rollback would silently ignore a new flag on the old method.
    out = _call("edit_notes_reversible" if reversible else "edit_notes", params)
    return {**out, "changes": counts, "warnings": warnings}


@_read
def live_analyze_harmony(
    clips: Annotated[list[ClipRef], Field(min_length=1, max_length=16)],
    key: Text | None = None,
    per: Literal["bar", "beat"] = "bar",
    time_from: Annotated[float, Field(ge=0, le=16384)] | None = None,
    time_span: Annotated[float, Field(gt=0, le=16384)] | None = None,
) -> dict:
    """Harmony of 1-16 MIDI clips, loops included: key estimate with confidence (0-1; relative
    keys score close), a chord per bar or beat, notes outside the key (or the `key` you name),
    semitone and tritone clashes between tracks, and shared register. Leave drum clips out.
    Session clips are compared as if launched together at beat 0, Arrangement clips on the
    timeline; do not mix them. Bars use the Set's current time signature. Reads notes, not
    sound: transposing devices and audio clips are not seen."""
    named = parse_key(key) if key else None
    if (time_from is None) != (time_span is None):
        raise Invalid("give time_from and time_span together")
    addresses = [c.model_dump(exclude_none=True) for c in clips]
    if len({"arrangement" in a for a in addresses}) > 1:
        raise Invalid("give only Session clips or only Arrangement clips")
    if len({tuple(sorted(a.items())) for a in addresses}) < len(addresses):
        raise Invalid("the same clip is listed twice")
    timeline = "arrangement" in addresses[0]
    rows = _call("get_clips", {"clips": addresses, "detail": False})["clips"]
    parts, about = [], []
    for clip, address, row in zip(clips, addresses, rows, strict=True):
        if row.get("empty"):
            raise Invalid(f"no clip at {address}")
        start, end = row["markers"]
        place = {"at": row["start"] if timeline else 0.0, "start": start, "end": end}
        place.update(loop=row["loop"], looping=bool(row["looping"]))
        parts.append((_read_notes(clip), place, address["track"], row))
        about.append({**address, "name": row.get("name"), "notes": len(parts[-1][0])})
    if timeline:
        lengths = [row["end"] - row["start"] for *_, row in parts]
    else:  # loops repeat until the longest clip has played once
        once = [
            (p["loop"][1] if p["looping"] else p["end"]) - p["start"] for _, p, *_ in parts
        ]
        lengths = [max(once) if p["looping"] else None for _, p, *_ in parts]
    notes: list[dict] = []
    for (found, place, track, _row), length in zip(parts, lengths, strict=True):
        notes += harmony.unroll(found, place, track, length)
        if len(notes) > harmony.MAX_NOTES:
            raise Invalid(f"more than {harmony.MAX_NOTES} notes; use fewer or shorter clips")
    if not notes:
        raise Invalid("those clips hold no unmuted notes that play")
    if time_from is not None:
        span = (time_from, time_from + time_span)
    else:
        first = min(p["at"] for _, p, *_ in parts) if timeline else 0.0
        span = (first, max(n["end"] for n in notes))
    signature = _call("session_info")["signature"]
    segment = 1.0 if per == "beat" else signature[0] * 4 / signature[1]
    return _untrusted({"clips": about, **harmony.analyze(notes, *span, segment, named)})
