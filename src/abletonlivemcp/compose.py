"""Write MIDI notes from a short description: chords, arpeggios, Euclidean rhythms, drum grids,
basslines and melodies. Pure functions, no Live. The same arguments and seed give the same notes.

Times are beats. Rows carry the fields the clip tools accept, and only those that differ from
their defaults.
"""

from __future__ import annotations

import math
import random
import re
from itertools import groupby

from .errors import Invalid
from .theory import Chord, Key, nearest_in, note_class, parse_chord, parse_key, pitch_name

MAX_BEATS = 1024.0
MIN_GATE = 0.05

# General MIDI drum notes, which most of Live's own kits follow.
PADS = {
    "kick": 36, "rim": 37, "snare": 38, "clap": 39, "low_tom": 41, "hat": 42, "closed_hat": 42,
    "pedal_hat": 44, "mid_tom": 45, "open_hat": 46, "high_tom": 48, "crash": 49, "ride": 51,
    "tambourine": 54, "cowbell": 56, "shaker": 70,
}  # fmt: skip

ARP_STYLES = ("up", "down", "updown", "downup", "converge", "random")
BASS_STYLES = ("root", "octave", "offbeat", "reese", "rolling")
CONTOURS = ("arch", "up", "down", "wave", "flat")

# One 4/4 bar of sixteenths: (step, length, tone, loudness). Steps 4 and 12 stay free for the snare.
ROLLING = (
    (0, 2, "root", 1.0), (2, 1, "root", 0.8), (3, 1, "root", 0.6), (6, 2, "root", 1.0),
    (8, 1, "octave", 0.8), (9, 1, "root", 0.6), (11, 1, "root", 0.8), (13, 1, "fifth", 0.8),
    (14, 2, "root", 0.9),
)  # fmt: skip

# What each kind reads, with its default (None: optional without one). `velocity`, `seed`,
# `start` and `repeat` work for every kind.
OPTIONS: dict[str, dict] = {
    "chords": {
        "chords": ..., "key": None, "beats_per_chord": 4.0, "octave": 3, "inversion": 0,
        "voice_leading": False, "rhythm": None, "rate": 0.25, "gate": 1.0,
    },
    "arp": {
        "chords": ..., "key": None, "beats_per_chord": 4.0, "octave": 3, "inversion": 0,
        "voice_leading": False, "rhythm": None, "style": "up", "octaves": 1, "rate": 0.25,
        "gate": 1.0,
    },
    "euclid": {"euclid": ..., "rate": 0.25, "length": 4.0, "gate": 1.0},
    "drums": {"drums": ..., "rate": 0.25, "gate": 1.0},
    "bassline": {
        "chords": ..., "key": None, "beats_per_chord": 4.0, "octave": 1, "style": "root",
        "rate": 0.5, "gate": 1.0,
    },
    "melody": {
        "key": ..., "chords": None, "beats_per_chord": 4.0, "octave": 3, "contour": "arch",
        "density": 0.6, "rate": 0.5, "length": None, "gate": 1.0,
    },
}  # fmt: skip


def options(kind: str, given: dict) -> dict:
    """The kind's options with defaults filled in; anything it does not read refuses."""
    known = OPTIONS[kind]
    given = {k: v for k, v in given.items() if v is not None}
    extra = sorted(set(given) - set(known))
    if extra:
        raise Invalid(f"kind {kind!r} does not use {', '.join(extra)}; it uses {', '.join(known)}")
    missing = [k for k, v in known.items() if v is ... and k not in given]
    if missing:
        raise Invalid(f"kind {kind!r} needs {', '.join(missing)}")
    return {**known, **given}


def compose(
    kind: str,
    given: dict,
    *,
    velocity: float = 100,
    seed: int = 0,
    start: float = 0.0,
    repeat: int = 1,
    limit: int,
) -> dict:
    """``{"notes", "length"[, "chords"]}``; refuses past ``limit`` notes."""
    opts = options(kind, given)
    opts["key"] = parse_key(opts["key"]) if opts.get("key") else None
    spans = _progression(opts) if opts.get("chords") else []
    rng = random.Random(seed)
    notes, length = _KINDS[kind](opts, spans, rng)
    if len(notes) * repeat > limit:
        raise Invalid(
            f"that makes {len(notes) * repeat} notes; one call returns at most {limit} "
            "(use fewer bars, chords or repeats, or a slower rate)"
        )
    if length * repeat > MAX_BEATS:
        raise Invalid(f"that is {length * repeat:g} beats long; the limit is {MAX_BEATS:g}")
    rows = []
    for turn in range(repeat):
        for at, duration, pitch, loudness, chance in notes:
            if not 0 <= pitch <= 127:
                raise Invalid(f"a note would be at pitch {pitch}, outside 0..127; change 'octave'")
            row = {
                "pitch": pitch,
                "start_time": round(start + turn * length + at, 6),
                "duration": round(max(duration, 0.01), 6),
                "velocity": min(127, max(1, int(velocity * loudness + 0.5))),
            }
            if chance < 1:
                row["probability"] = chance
            rows.append(row)
    rows.sort(key=lambda n: (n["start_time"], n["pitch"]))
    out = {"notes": rows, "length": round(length * repeat, 6)}
    if spans:
        out["chords"] = [
            {"chord": c.name, "start": round(start + at, 6), "beats": n} for at, n, c in spans
        ]
    return out


def lines(notes: list[dict]) -> list[str]:
    """One line per onset: ``0: A2 C3 E3 | 4 beats | v100``."""
    out = []
    for at, group in groupby(notes, key=lambda n: n["start_time"]):
        shapes: dict[tuple, list[str]] = {}
        for n in group:
            shape = (n["duration"], n["velocity"], n.get("probability", 1))
            shapes.setdefault(shape, []).append(pitch_name(n["pitch"]))
        for (duration, velocity, chance), names in shapes.items():
            tail = f" | chance {chance:g}" if chance < 1 else ""
            out.append(f"{at:g}: {' '.join(names)} | {duration:g} beats | v{velocity:g}{tail}")
    return out


# ---- inputs -----------------------------------------------------------------------------------


def parse_pad(name: str | int) -> int:
    """A MIDI number, a drum name from PADS, or a note name such as C1."""
    text = str(name).strip()
    if re.fullmatch(r"\d{1,3}", text) and int(text) <= 127:
        return int(text)
    plain = text.lower().replace(" ", "_")
    if plain in PADS:
        return PADS[plain]
    match = re.fullmatch(r"([A-G][#b]?)(-?\d)", text)
    if match:
        pitch = _place(note_class(match[1]), int(match[2]))
        if 0 <= pitch <= 127:
            return pitch
    raise Invalid(
        f"unknown pad {text[:40]!r}: use a MIDI number 0-127, a note like C1, or one of "
        f"{', '.join(PADS)}"
    )


def parse_steps(text: str, where: str) -> tuple[list[tuple[int, int, float, float]], int]:
    """``x`` hit, ``X`` accent, ``o`` ghost, ``1``-``9`` a hit with 10-90 % chance, ``-`` hold,
    ``.`` rest; ``|`` and spaces are ignored. ``([(step, steps, loudness, chance)], total)``."""
    steps = [c for c in text if c not in "| "]
    if not steps:
        raise Invalid(f"{where} is empty")
    hits: list[list] = []
    held = False
    for i, c in enumerate(steps):
        if c == "-":
            if held:
                hits[-1][1] += 1
            continue
        held = c != "."
        if c == ".":
            continue
        if c in "123456789":
            hits.append([i, 1, 1.0, int(c) / 10])
        elif c in "xXo":
            hits.append([i, 1, {"x": 1.0, "X": 1.2, "o": 0.5}[c], 1.0])
        else:
            raise Invalid(f"{where}: unknown step {c!r}; use x X o 1-9 - .")
    return [tuple(h) for h in hits], len(steps)


def _progression(opts: dict) -> list[tuple[float, float, Chord]]:
    """``[(start, beats, chord)]``. ``Am7:2`` gives that chord its own length."""
    spans, at = [], 0.0
    for token in opts["chords"]:
        symbol, colon, beats = token.partition(":")
        size = opts["beats_per_chord"]
        if colon:
            try:
                size = float(beats)
            except ValueError:
                size = 0.0
            if not 0 < size <= MAX_BEATS:
                raise Invalid(f"bad chord length in {token[:40]!r}: write beats, like Am7:2")
        spans.append((at, size, parse_chord(symbol, opts["key"])))
        at += size
    if at > MAX_BEATS:
        raise Invalid(f"the chords last {at:g} beats; the limit is {MAX_BEATS:g}")
    return spans


def _place(pitch_class: int, octave: int) -> int:
    return pitch_class + 12 * (octave + 2)


# ---- chords and arpeggios ---------------------------------------------------------------------


def voicings(spans, octave: int, inversion: int, lead: bool) -> list[list[int]]:
    """Pitches per chord, low to high. ``lead`` picks the inversion nearest the chord before."""
    out: list[list[int]] = []
    upper: list[int] = []
    for _at, _beats, chord in spans:
        root = _place(chord.root, octave)
        stack = [root + t for t in chord.tones]
        if inversion >= len(stack):
            raise Invalid(
                f"inversion {inversion} needs {inversion + 1} notes; "
                f"{chord.name!r} has {len(stack)}"
            )
        if lead and upper:
            before = upper
            options = [
                [p + shift for p in _invert(stack, n)]
                for shift in (-12, 0, 12)
                for n in range(len(stack))
            ]
            upper = min(options, key=lambda v: (_distance(before, v), v))
        else:
            upper = _invert(stack, inversion)
        voiced = upper
        if chord.bass is not None and upper[0] % 12 != chord.bass:
            voiced = [upper[0] - (upper[0] - chord.bass) % 12, *upper]
        out.append(voiced)
    return out


def _invert(stack: list[int], times: int) -> list[int]:
    stack = sorted(stack)
    for _ in range(times):
        low = stack.pop(0) + 12
        while low in stack:
            low += 12
        stack = sorted([*stack, low])
    return stack


def _distance(a: list[int], b: list[int]) -> int:
    return sum(min(abs(x - y) for y in b) for x in a) + sum(min(abs(x - y) for x in a) for y in b)


def _hits(opts: dict, beats: float):
    """The rhythm, repeated over ``beats``: ``(offset, duration, loudness, chance)``."""
    rate = opts["rate"]
    hits, size = parse_steps(opts["rhythm"], "rhythm")
    for turn in range(math.ceil(beats / (size * rate) - 1e-9)):
        for step, steps, loudness, chance in hits:
            at = (turn * size + step) * rate
            if at < beats - 1e-9:
                yield at, min(steps * rate, beats - at), loudness, chance


def _chords(opts, spans, _rng):
    notes = []
    voiced = voicings(spans, opts["octave"], opts["inversion"], opts["voice_leading"])
    for (at, beats, _chord), pitches in zip(spans, voiced, strict=True):
        hits = _hits(opts, beats) if opts["rhythm"] else [(0.0, beats, 1.0, 1.0)]
        for offset, size, loudness, chance in hits:
            notes += [(at + offset, size * opts["gate"], p, loudness, chance) for p in pitches]
    return notes, _end(spans)


def _end(spans) -> float:
    return spans[-1][0] + spans[-1][1]


def _arp_order(pitches: list[int], octaves: int, style: str) -> list[int]:
    up = sorted({p + 12 * o for p in pitches for o in range(octaves)})
    if style == "down":
        return up[::-1]
    if style == "updown":
        return up + up[-2:0:-1]
    if style == "downup":
        return up[::-1] + up[1:-1]
    if style == "converge":
        return [up[i // 2] if i % 2 == 0 else up[-1 - i // 2] for i in range(len(up))]
    return up


def _arp(opts, spans, rng):
    if opts["style"] not in ARP_STYLES:
        raise Invalid(f"arp style must be one of {', '.join(ARP_STYLES)}")
    notes, rate = [], opts["rate"]
    opts = {**opts, "rhythm": opts["rhythm"] or "x"}
    voiced = voicings(spans, opts["octave"], opts["inversion"], opts["voice_leading"])
    for (at, beats, _chord), pitches in zip(spans, voiced, strict=True):
        order = _arp_order(pitches, opts["octaves"], opts["style"])
        previous = None
        for i, (offset, size, loudness, chance) in enumerate(_hits(opts, beats)):
            pitch = order[i % len(order)]
            if opts["style"] == "random":
                pool = [p for p in order if p != previous] or order
                pitch = previous = pool[int(rng.random() * len(pool))]
            size = size - min(rate, size) * (1 - opts["gate"])
            notes.append((at + offset, size, pitch, loudness, chance))
    return notes, _end(spans)


# ---- rhythms ----------------------------------------------------------------------------------


def euclid_steps(pulses: int, steps: int, rotate: int = 0) -> list[int]:
    """``pulses`` hits spread as evenly as possible over ``steps``, starting on step 0 and then
    moved ``rotate`` steps later."""
    if pulses > steps:
        raise Invalid(f"euclid: {pulses} pulses do not fit in {steps} steps")
    return sorted((i + rotate) % steps for i in range(steps) if i * pulses % steps < pulses)


def _euclid(opts, _spans, _rng):
    notes, rate, length = [], opts["rate"], opts["length"]
    for row in opts["euclid"]:
        pitch = parse_pad(row["pitch"])
        hits = euclid_steps(row["pulses"], row["steps"], row.get("rotate", 0))
        for turn in range(math.ceil(length / (row["steps"] * rate) - 1e-9)):
            for step in hits:
                at = (turn * row["steps"] + step) * rate
                if at < length - 1e-9:
                    size = min(rate, length - at) * opts["gate"]
                    notes.append((at, size, pitch, 1.0, 1.0))
    return notes, length


def _drums(opts, _spans, _rng):
    notes, rate, longest, seen = [], opts["rate"], 0, {}
    rows = []
    for pad, text in opts["drums"].items():
        pitch = parse_pad(pad)
        if pitch in seen:
            raise Invalid(f"drums: {pad!r} and {seen[pitch]!r} are the same pad ({pitch})")
        seen[pitch] = pad
        hits, size = parse_steps(text, f"drums[{pad!r}]")
        rows.append((pitch, hits, size))
        longest = max(longest, size)
    for pitch, hits, size in rows:  # a shorter row loops until the longest one ends
        for first in range(0, longest, size):
            for step, steps, loudness, chance in hits:
                at = first + step
                if at < longest:
                    held = min(steps, longest - at) * rate * opts["gate"]
                    notes.append((at * rate, held, pitch, loudness, chance))
    return notes, longest * rate


# ---- bassline ---------------------------------------------------------------------------------


def _bassline(opts, spans, _rng):
    style, rate, gate = opts["style"], opts["rate"], opts["gate"]
    if style not in BASS_STYLES:
        raise Invalid(f"bassline style must be one of {', '.join(BASS_STYLES)}")
    notes: list[tuple] = []
    for at, beats, chord in spans:
        low = _place(chord.root if chord.bass is None else chord.bass, opts["octave"])
        if style == "reese":
            if notes and notes[-1][2] == low:  # the same note again is one long note
                first = notes.pop()
                at, beats = first[0], at + beats - first[0]
            notes.append((at, beats, low, 1.0, 1.0))
        elif style == "rolling":
            fifth = next((t for t in chord.tones if t in (6, 7, 8)), 0)
            tones = {"root": low, "octave": low + 12, "fifth": low}
            if chord.bass is None:
                tones["fifth"] = low + fifth
            bar = 0
            while bar * 4 < beats:
                for step, steps, tone, loudness in ROLLING:
                    offset = bar * 4 + step * 0.25
                    if offset < beats - 1e-9:
                        size = min(steps * 0.25, beats - offset)
                        notes.append((at + offset, size * gate, tones[tone], loudness, 1.0))
                bar += 1
        else:
            # root: every beat; offbeat: the second half of every beat; octave: every `rate`
            size = rate if style == "octave" else 1.0
            shift = 0.5 if style == "offbeat" else 0.0
            for i in range(math.ceil((beats - shift) / size - 1e-9)):
                offset = i * size + shift
                pitch = low + 12 if style == "octave" and i % 2 else low
                held = min(size - shift, beats - offset) * gate
                notes.append((at + offset, held, pitch, 1.0, 1.0))
    if style == "reese":
        notes = [(at, size * gate, *rest) for at, size, *rest in notes]
    return notes, _end(spans)


# ---- melody -----------------------------------------------------------------------------------


def _curve(contour: str, x: float) -> float:
    if contour == "up":
        return x
    if contour == "down":
        return 1 - x
    if contour == "arch":
        return 1 - abs(2 * x - 1)
    if contour == "wave":
        return 0.5 - 0.5 * math.cos(4 * math.pi * x)
    return 0.5


def _melody(opts, spans, rng):
    key: Key = opts["key"]
    rate, gate = opts["rate"], opts["gate"]
    length = opts["length"] or (_end(spans) if spans else 16.0)
    if length > MAX_BEATS:
        raise Invalid(f"that is {length:g} beats long; the limit is {MAX_BEATS:g}")
    onsets = []
    for i in range(math.ceil(length / rate - 1e-9)):
        at = i * rate
        strong = abs(at / 2 - round(at / 2)) < 1e-6  # beats 1 and 3 always sound
        if rng.random() < opts["density"] or strong:
            onsets.append((at, strong))
    low = _place(key.tonic, opts["octave"])
    notes, previous = [], None
    for i, (at, strong) in enumerate(onsets):
        target = low + 12 * _curve(opts["contour"], at / max(onsets[-1][0], rate))
        pool = key.classes
        if spans and strong:
            pool = next((c.classes for s, n, c in spans if s <= at < s + n), pool)
        last = i == len(onsets) - 1
        if last and not (spans and strong):
            pool = frozenset({key.tonic})
        wanted = target + (0 if last else 3 * (rng.random() - 0.5))
        choices = [p for p in range(low, low + 15) if p % 12 in pool] or [
            nearest_in(low, pool)
        ]
        pitch = min(choices, key=lambda p: (abs(p - wanted) + 1.5 * (p == previous), p))
        previous = pitch
        until = onsets[i + 1][0] if not last else length
        notes.append((at, min(until - at, 2.0) * gate, pitch, 1.0 if strong else 0.85, 1.0))
    return notes, length


_KINDS = {
    "chords": _chords,
    "arp": _arp,
    "euclid": _euclid,
    "drums": _drums,
    "bassline": _bassline,
    "melody": _melody,
}
