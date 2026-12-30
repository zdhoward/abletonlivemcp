"""Vital preset (.vital) codec: strict JSON in, human units out, edited copies back.

Parameter names, stored ranges, display scales and choice names follow Vital 1.0's published
parameter table. Vital migrates presets older than 0.9.0 while loading, which can rewrite edited
values, so those are readable but never a source for a copy; layouts newer than 1.0 are refused.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from .errors import Invalid

MAX_BYTES = 64 * 1024 * 1024  # wavetables and samples are embedded; 10 MB presets are common
OLDEST_EDITABLE = (0, 9, 0)
NEWEST_LAYOUT = (1, 0)
MOD_SLOTS = 64
TOLERANCE = 1e-4  # covers the rounding of reported values and bounds (5 significant digits)

_VERSION = re.compile(r"(\d{1,4})\.(\d{1,4})\.(\d{1,4})")
_ID = re.compile(r"[a-z0-9_]{1,64}")


@dataclass(frozen=True)
class Param:
    """One control: stored range, and how the stored number maps to a human value."""

    lo: float
    hi: float
    unit: str = ""
    scale: str = "linear"
    mult: float = 1.0
    offset: float = 0.0
    integer: bool = False
    choices: tuple[str, ...] = ()
    switch: bool = False

    def human(self, stored: float) -> float:
        value = _SCALES[self.scale][0](stored)
        return value * self.mult + self.offset

    def stored(self, value: float) -> float:
        return _SCALES[self.scale][1]((value - self.offset) / self.mult)

    def bounds(self) -> tuple[float, float]:
        a, b = self.human(self.lo), self.human(self.hi)
        return min(a, b), max(a, b)


_SCALES: dict[str, tuple[Callable[[float], float], Callable[[float], float]]] = {
    "linear": (lambda v: v, lambda v: v),
    "square": (lambda v: v * v, math.sqrt),
    "quartic": (lambda v: v**4, lambda v: v**0.25),
    "root": (math.sqrt, lambda v: v * v),
    "exp2": (lambda v: 2.0**v, math.log2),
    "period": (lambda v: 2.0**-v, lambda v: -math.log2(v)),
    "note": (lambda v: 440.0 * 2.0 ** ((v - 69) / 12), lambda v: 69 + 12 * math.log2(v / 440)),
}


def _pct(lo=0.0, hi=1.0, mult=100.0, scale="linear") -> Param:
    return Param(lo, hi, "%", scale, mult)


def _int(lo, hi, unit="", mult=1.0) -> Param:
    return Param(lo, hi, unit, mult=mult, integer=True)


def _enum(*names: str, first: int = 0) -> Param:
    return Param(first, first + len(names) - 1, integer=True, choices=names)


def _hz(lo=8.0, hi=136.0) -> Param:
    return Param(lo, hi, "Hz", "note")


def _rate(lo, hi) -> Param:
    return Param(lo, hi, "Hz", "exp2")


def _db(lo, hi) -> Param:
    return Param(lo, hi, "dB")


SWITCH = Param(0, 1, integer=True, switch=True)
SEMITONES = _int(-48, 48, "semitones")
CENTS = Param(-1, 1, "cents", mult=100)
DEGREES = Param(0, 1, "degrees", mult=360)
LEVEL = _pct(scale="square")
PAN = _pct(-1)
SYNC = ("Seconds", "Tempo", "Tempo Dotted", "Tempo Triplets")
TEMPOS = (
    "Freeze", "32/1", "16/1", "8/1", "4/1", "2/1", "1/1",
    "1/2", "1/4", "1/8", "1/16", "1/32", "1/64",
)  # fmt: skip
DESTINATION = _enum(
    "Filter 1", "Filter 2", "Filter 1+2", "Effects", "Direct Out", "Chorus", "Compressor",
    "Delay", "Distortion", "EQ", "FX Filter", "Flanger", "Phaser", "Reverb",
)  # fmt: skip
MODELS = ("Analog", "Dirty", "Ladder", "Digital", "Diode", "Formant", "Comb", "Phaser")
_COMMON_STYLES = ("12dB", "24dB", "Notch Blend", "Notch Spread", "B/P/N")
STYLES = {
    **dict.fromkeys(MODELS[:4], _COMMON_STYLES),
    "Diode": ("Low Shelf", "Low Cut"),
    "Formant": ("AOIE", "AIUO"),
    "Comb": (
        "Low High Comb", "Low High Flange+", "Low High Flange-",
        "Band Spread Comb", "Band Spread Flange+", "Band Spread Flange-",
    ),
    "Phaser": ("Positive", "Negative"),
}  # fmt: skip


def _osc(number: int) -> dict[str, Param]:
    a, b = (n for n in (1, 2, 3) if n != number)
    return {
        "on": SWITCH,
        "level": LEVEL,
        "pan": PAN,
        "transpose": SEMITONES,
        "tune": CENTS,
        "midi_track": SWITCH,
        "destination": DESTINATION,
        "wave_frame": Param(0, 256, "frame"),
        "smooth_interpolation": SWITCH,
        "phase": DEGREES,
        "random_phase": _pct(),
        "unison_voices": _int(1, 16, "voices"),
        "unison_detune": _pct(0, 10, 1.0, "square"),
        "unison_blend": _pct(),
        "stereo_spread": _pct(),
        "detune_range": Param(0, 48, "semitones"),
        "detune_power": Param(-5, 5),
        "stack_style": _enum(
            "Unison", "Center Drop 12", "Center Drop 24", "Octave", "2x Octave", "Power Chord",
            "2x Power Chord", "Major Chord", "Minor Chord", "Harmonics", "Odd Harmonics",
        ),
        "frame_spread": Param(-128, 128, "frame"),
        "spectral_unison": SWITCH,
        "distortion_type": _enum(
            "None", "Sync", "Formant", "Quantize", "Bend", "Squeeze", "Pulse",
            f"FM <- Osc {a}", f"FM <- Osc {b}", "FM <- Sample",
            f"RM <- Osc {a}", f"RM <- Osc {b}", "RM <- Sample",
        ),
        "distortion_amount": _pct(),
        "distortion_phase": DEGREES,
        "distortion_spread": _pct(-0.5, 0.5, 200.0),
        "spectral_morph_type": _enum(
            "None", "Vocode", "Formant Scale", "Harmonic Stretch", "Inharmonic Stretch", "Smear",
            "Random Amplitudes", "Low Pass", "High Pass", "Phase Disperse", "Shepard Tone",
            "Spectral Time Skew",
        ),
        "spectral_morph_amount": _pct(),
        "spectral_morph_spread": _pct(-0.5, 0.5, 200.0),
    }  # fmt: skip


FILTER = {
    "on": SWITCH,
    "model": _enum(*MODELS),
    "style": Param(0, 9, integer=True),  # its choices depend on the model: see _spec()
    "cutoff": _hz(),
    "resonance": _pct(),
    "drive": _db(0, 20),
    "mix": _pct(),
    "keytrack": _pct(-1),
    "blend": Param(0, 2),
    "blend_transpose": Param(0, 84, "semitones"),
    "formant_x": _pct(),
    "formant_y": _pct(),
    "formant_transpose": Param(-12, 12, "semitones"),
    "formant_resonance": _pct(0.3),
    "formant_spread": _pct(-1),
}
_LONG = Param(0, 2.37842, "s", "quartic")
_SHORT = Param(0, 1.4142135624, "s", "quartic")
_CURVE = Param(-20, 20)
ENVELOPE = {
    "delay": _SHORT,
    "attack": _LONG,
    "hold": _SHORT,
    "decay": _LONG,
    "sustain": _pct(),
    "release": _LONG,
    "attack_power": _CURVE,
    "decay_power": _CURVE,
    "release_power": _CURVE,
}
_CLOCK = {
    "sync": _enum(*SYNC, "Keytrack"),
    "frequency": _rate(-7, 9),
    "tempo": _enum(*TEMPOS),
    "keytrack_transpose": _int(-60, 36, "semitones"),
    "keytrack_tune": CENTS,
}
LFO = {
    "sync_type": _enum(
        "Trigger", "Sync", "Envelope", "Sustain Envelope", "Loop Point", "Loop Hold"
    ),
    **_CLOCK,
    "phase": DEGREES,
    "delay_time": Param(0, 4, "s"),
    "fade_time": Param(0, 8, "s"),
    "smooth_mode": SWITCH,
    "smooth_time": Param(-10, 4, "s", "exp2"),
    "stereo": Param(-0.5, 0.5, "cycles"),
}
RANDOM = {
    "style": _enum("Perlin", "Sample & Hold", "Sine Interpolate", "Lorenz Attractor"),
    **_CLOCK,
    "stereo": SWITCH,
    "sync_type": SWITCH,
}


def _sweep(slowest: float, fastest: float) -> dict[str, Param]:
    return {
        "on": SWITCH,
        "sync": _enum(*SYNC),
        "frequency": _rate(slowest, fastest),
        "tempo": _enum(*TEMPOS[:11]),
    }


_DELAY_TEMPO = _enum(*TEMPOS[4:], first=4)
_DELAY_TIME = Param(-2, 9, "s", "period")
_SHELF_NOTE = _hz(0, 128)
EFFECTS: dict[str, dict[str, Param]] = {
    "chorus": {
        **_sweep(-6, 3),
        "dry_wet": _pct(),
        "feedback": _pct(-0.95, 0.95),
        "mod_depth": _pct(),
        "voices": _int(1, 4, "voices", 4),
        "cutoff": _hz(),
        "spread": _pct(),
        "delay_1": Param(-10, -5.64386, "ms", "exp2", 1000),
        "delay_2": Param(-10, -5.64386, "ms", "exp2", 1000),
    },
    "compressor": {
        "on": SWITCH,
        "mix": _pct(),
        "attack": _pct(),
        "release": _pct(),
        "enabled_bands": _enum("Multiband", "Low Band", "High Band", "Single Band"),
        **{
            f"{band}_{name}": spec
            for band in ("low", "band", "high")
            for name, spec in {
                "gain": _db(-30, 30),
                "upper_threshold": _db(-80, 0),
                "lower_threshold": _db(-80, 0),
                "upper_ratio": Param(0, 1),
                "lower_ratio": Param(-1, 1),
            }.items()
        },
    },
    "delay": {
        "on": SWITCH,
        "dry_wet": _pct(),
        "feedback": _pct(-1),
        "style": _enum("Mono", "Stereo", "Ping Pong", "Mid Ping Pong"),
        "sync": _enum(*SYNC),
        "frequency": _DELAY_TIME,
        "tempo": _DELAY_TEMPO,
        "aux_sync": _enum(*SYNC),
        "aux_frequency": _DELAY_TIME,
        "aux_tempo": _DELAY_TEMPO,
        "filter_cutoff": _hz(),
        "filter_spread": _pct(),
    },
    "distortion": {
        "on": SWITCH,
        "type": _enum(
            "Soft Clip", "Hard Clip", "Linear Fold", "Sine Fold", "Bit Crush", "Down Sample"
        ),
        "drive": _db(-30, 30),
        "mix": _pct(),
        "filter_order": _enum("None", "Pre", "Post"),
        "filter_cutoff": _hz(),
        "filter_resonance": _pct(),
        "filter_blend": Param(0, 2),
    },
    "eq": {
        "on": SWITCH,
        **{
            f"{band}_{name}": spec
            for band, other in (("low", "High Pass"), ("band", "Notch"), ("high", "Low Pass"))
            for name, spec in {
                "mode": _enum("Shelf", other),
                "cutoff": _hz(),
                "gain": _db(-15, 15),
                "resonance": _pct(scale="square"),
            }.items()
        },
    },
    "flanger": {
        **_sweep(-5, 2),
        "dry_wet": _pct(0, 0.5, 200.0),
        "feedback": _pct(-1),
        "mod_depth": _pct(),
        "center": _hz(),
        "phase_offset": DEGREES,
    },
    "phaser": {
        **_sweep(-5, 2),
        "dry_wet": _pct(),
        "feedback": _pct(),
        "mod_depth": Param(0, 48, "semitones"),
        "center": _hz(),
        "blend": Param(0, 2),
        "phase_offset": DEGREES,
    },
    "reverb": {
        "on": SWITCH,
        "dry_wet": _pct(),
        "decay_time": Param(-6, 6, "s", "exp2"),
        "size": _pct(),
        "delay": Param(0, 0.3, "ms", mult=1000),
        "pre_low_cutoff": _SHELF_NOTE,
        "pre_high_cutoff": _SHELF_NOTE,
        "low_shelf_cutoff": _SHELF_NOTE,
        "low_shelf_gain": _db(-6, 0),
        "high_shelf_cutoff": _SHELF_NOTE,
        "high_shelf_gain": _db(-6, 0),
        "chorus_amount": _pct(scale="square"),
        "chorus_frequency": _rate(-8, 3),
    },
}
VOICE = {
    "volume": Param(0, 7399.4404, "dB", "root", offset=-80),
    "polyphony": _int(1, 32, "voices"),
    "voice_transpose": SEMITONES,
    "voice_tune": CENTS,
    "velocity_track": _pct(-1),
    "pitch_bend_range": _int(0, 48, "semitones"),
    "legato": SWITCH,
    "portamento_time": Param(-10, 4, "s", "exp2"),
    "portamento_slope": Param(-8, 8),
    "portamento_force": SWITCH,
    "portamento_scale": SWITCH,
    "stereo_routing": _pct(),
    "stereo_mode": _enum("Spread", "Rotate"),
    "voice_priority": _enum("Newest", "Oldest", "Highest", "Lowest", "Round Robin"),
    "voice_override": _enum("Kill", "Steal"),
    "oversampling": _enum("1x", "2x", "4x", "8x"),
}
SAMPLE = {
    "on": SWITCH,
    "level": LEVEL,
    "pan": PAN,
    "transpose": SEMITONES,
    "tune": CENTS,
    "keytrack": SWITCH,
    "loop": SWITCH,
    "bounce": SWITCH,
    "random_phase": SWITCH,
    "destination": DESTINATION,
}
MODULATION = {"amount": _pct(-1), "bipolar": SWITCH, "stereo": SWITCH, "bypass": SWITCH}


def _build() -> dict[str, dict[str, Param]]:
    def named(prefix: str, group: dict[str, Param]) -> dict[str, Param]:
        return {f"{prefix}_{name}": spec for name, spec in group.items()}

    return {
        "voice": VOICE,
        "macros": {f"macro_control_{n}": _pct() for n in range(1, 5)},
        **{f"osc_{n}": named(f"osc_{n}", _osc(n)) for n in (1, 2, 3)},
        "sample": named("sample", SAMPLE),
        **{f"filter_{n}": named(f"filter_{n}", {**FILTER, "filter_input": SWITCH}) for n in (1, 2)},
        "filter_fx": named("filter_fx", FILTER),
        **{f"env_{n}": named(f"env_{n}", ENVELOPE) for n in range(1, 7)},
        **{f"lfo_{n}": named(f"lfo_{n}", LFO) for n in range(1, 9)},
        **{f"random_{n}": named(f"random_{n}", RANDOM) for n in range(1, 5)},
        **{name: named(name, group) for name, group in EFFECTS.items()},
        "modulations": {
            name: spec
            for n in range(1, MOD_SLOTS + 1)
            for name, spec in named(f"modulation_{n}", MODULATION).items()
        },
    }


SECTIONS = _build()
PARAMS = {name: spec for group in SECTIONS.values() for name, spec in group.items()}
SECTION_OF = {name: section for section, group in SECTIONS.items() for name in group}


# --- strict decoding -------------------------------------------------------------------------


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise Invalid("malformed preset: a number is out of range")
    return value


def _constant(text: str):
    raise Invalid(f"malformed preset: {text} is not JSON")


def _unique(pairs: list[tuple[str, object]]) -> dict:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise Invalid("malformed preset: a JSON object repeats a key")
    return out


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


@dataclass(frozen=True)
class Preset:
    doc: dict
    version: tuple[int, int, int]

    @property
    def settings(self) -> dict:
        return self.doc["settings"]

    @property
    def editable(self) -> bool:
        return self.version >= OLDEST_EDITABLE

    def connections(self) -> dict[int, tuple[str, str]]:
        """Connected modulation slots, 1-based: (source, destination)."""
        return {
            n: (row["source"], row["destination"])
            for n, row in enumerate(self.settings["modulations"], 1)
            if row["source"] and row["destination"]
        }


def parse(raw: bytes) -> Preset:
    """Decode a preset; anything that is not a well-formed supported Vital preset refuses."""
    try:
        doc = json.loads(
            raw.decode("utf-8"),
            parse_float=_finite,
            parse_constant=_constant,
            object_pairs_hook=_unique,
        )
    except Invalid:
        raise
    except (ValueError, RecursionError) as exc:  # bad UTF-8, bad JSON, absurd integers
        raise Invalid("malformed preset: not valid UTF-8 JSON") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("settings"), dict):
        raise Invalid("malformed preset: no 'settings' object")
    found = _VERSION.fullmatch(str(doc.get("synth_version")))
    if not found:
        raise Invalid("malformed preset: no usable 'synth_version'")
    version = tuple(int(part) for part in found.groups())
    if version[:2] > NEWEST_LAYOUT:
        raise Invalid(
            f"preset saved by Vital {found.group()}: only layouts up to 1.0.x are supported"
        )
    settings = doc["settings"]
    rows = settings.get("modulations")
    if not isinstance(rows, list) or len(rows) > MOD_SLOTS:
        raise Invalid(f"malformed preset: 'modulations' must be a list of up to {MOD_SLOTS}")
    for row in rows:
        ends = (row.get("source"), row.get("destination")) if isinstance(row, dict) else (None,)
        if not all(isinstance(e, str) and (not e or _ID.fullmatch(e)) for e in ends):
            raise Invalid("malformed preset: bad modulation connection")
    for key in ("wavetables", "lfos"):
        if not isinstance(settings.get(key), list):
            raise Invalid(f"malformed preset: '{key}' must be a list")
    if not isinstance(settings.get("sample"), dict):
        raise Invalid("malformed preset: 'sample' must be an object")
    if not any(name in settings for name in PARAMS):
        raise Invalid("malformed preset: it holds no known Vital parameters")
    for name in PARAMS:
        if name in settings and not _number(settings[name]):
            raise Invalid(f"malformed preset: '{name}' is not a number")
    return Preset(doc, version)


def load(path: Path) -> Preset:
    if not path.is_file():
        raise Invalid(f"no such file: {path}")
    try:
        with open(path, "rb") as fh:
            raw = fh.read(MAX_BYTES + 1)
    except OSError as exc:
        raise Invalid(f"cannot read {path}: {exc.strerror}") from exc
    if len(raw) > MAX_BYTES:
        raise Invalid(f"file larger than {MAX_BYTES} bytes")
    return parse(raw)


# --- reading ---------------------------------------------------------------------------------


def _spec(name: str, settings: dict) -> Param:
    """The parameter's spec; a filter style's choices follow the filter's current model."""
    spec = PARAMS[name]
    if name.startswith("filter_") and name.endswith("_style"):
        model = settings.get(name.removesuffix("style") + "model", 0)
        if model in range(len(MODELS)):
            names = STYLES[MODELS[int(model)]]
            return replace(spec, hi=len(names) - 1, choices=names)
    return spec


def _tidy(value: float) -> float:
    return float(f"{value:.5g}")


def describe(name: str, settings: dict, limits: bool = True) -> dict:
    """One parameter as a row: value in human units plus, with `limits`, its range or choices."""
    spec, stored = _spec(name, settings), settings[name]
    row: dict = {"name": name}
    inside = spec.lo <= stored <= spec.hi
    if (spec.choices or spec.switch) and inside and stored == int(stored):
        index = int(stored - spec.lo)
        row["value"] = bool(index) if spec.switch else spec.choices[index]
    elif spec.choices or spec.switch:
        row["value"] = None
    else:
        try:
            value = _tidy(spec.human(stored))
            row["value"] = value if math.isfinite(value) else None
        except (ValueError, OverflowError):  # a wild stored number has no human value
            row["value"] = None
    if spec.unit:
        row["unit"] = spec.unit
    if limits and spec.choices:
        row["choices"] = list(spec.choices)
    elif limits and not spec.switch:
        low, high = spec.bounds()
        row |= {"min": _tidy(low), "max": _tidy(high)}
    if not inside or row["value"] is None:
        row |= {"out_of_range": True, "stored": stored}
    return row


def _modulators(preset: Preset) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for source, destination in preset.connections().values():
        out.setdefault(destination, []).append(source)
    return out


def available(preset: Preset) -> list[str]:
    return [
        section
        for section, group in SECTIONS.items()
        if (preset.connections() if section == "modulations" else group.keys() & preset.settings)
    ]


def active(preset: Preset) -> list[str]:
    """Sections that shape the sound: switched on, in use as a modulator, or always on."""
    sources = {source for source, _ in preset.connections().values()}
    sources |= {"voice", "macros", "env_1"}

    def used(section: str) -> bool:
        switch = f"{section}_on"
        return bool(preset.settings.get(switch)) if switch in PARAMS else section in sources

    return [section for section in available(preset) if used(section)]


def rows(preset: Preset, sections: list[str], limits: bool = True) -> dict[str, list[dict]]:
    modulators, links = _modulators(preset), preset.connections()
    out: dict[str, list[dict]] = {}
    for section in sections:
        out[section] = []
        for name in SECTIONS[section]:
            if name not in preset.settings:
                continue
            row = describe(name, preset.settings, limits)
            if section == "modulations":
                slot = int(name.split("_")[1])
                if slot not in links:
                    continue
                row["source"], row["destination"] = links[slot]
            if name in modulators:
                row["modulated_by"] = modulators[name]
            out[section].append(row)
    return out


def _text(value, limit: int = 500) -> str | None:
    return value[:limit] if isinstance(value, str) else None


def about(preset: Preset) -> dict:
    """Preset text and embedded content names (written by the preset's author: untrusted)."""
    doc, tables = preset.doc, preset.settings["wavetables"]
    return {
        "synth_version": doc["synth_version"],
        "preset_name": _text(doc.get("preset_name")),
        "author": _text(doc.get("author")),
        "style": _text(doc.get("preset_style")),
        "comments": _text(doc.get("comments"), 2000),
        "macro_names": [_text(doc.get(f"macro{n}")) for n in range(1, 5)],
        "wavetables": [
            _text(table.get("name")) if isinstance(table, dict) else None for table in tables[:3]
        ],
        "sample": _text(preset.settings["sample"].get("name")),
    }


# --- editing ---------------------------------------------------------------------------------


def encode(name: str, value: bool | float | str, spec: Param) -> float:
    """A human value as the number Vital stores; wrong types and ranges refuse."""
    if spec.switch:
        if not isinstance(value, bool):
            raise Invalid(f"'{name}' is a switch: give true or false")
        return float(value)
    if spec.choices:
        names = [choice.lower() for choice in spec.choices]
        if not isinstance(value, str) or value.strip().lower() not in names:
            raise Invalid(f"'{name}' must be one of {list(spec.choices)}")
        return float(spec.lo + names.index(value.strip().lower()))
    low, high = spec.bounds()
    span = f"{_tidy(low):g} to {_tidy(high):g} {spec.unit}".rstrip()
    if not _number(value) or not (
        low - TOLERANCE * abs(low) <= value <= high + TOLERANCE * abs(high)
    ):
        raise Invalid(f"'{name}' must be a number from {span}")
    stored = min(max(spec.stored(min(max(value, low), high)), spec.lo), spec.hi)
    if spec.integer:
        if abs(stored - round(stored)) > 1e-9:
            raise Invalid(f"'{name}' must be a multiple of {spec.mult:g}, from {span}")
        stored = round(stored)
    return float(stored)


def edit(preset: Preset, changes: dict[str, bool | float | str]) -> Preset:
    """A new preset with `changes` applied; every other field is carried over untouched."""
    if not preset.editable:
        raise Invalid(
            f"preset saved by Vital {preset.doc['synth_version']}: Vital converts presets older "
            "than 0.9.0 while loading, which can alter edits. Save it again in Vital first"
        )
    if not changes:
        raise Invalid("give at least one change")
    settings, links = dict(preset.settings), preset.connections()
    # Models first: a style is named by the model it will run with.
    for name in sorted(changes, key=lambda n: not n.endswith("_model")):
        if name not in PARAMS:
            raise Invalid(f"unknown parameter {name[:64]!r}: use a name from live_get_vital_preset")
        if name not in settings:
            raise Invalid(f"this preset does not store '{name}'")
        if SECTION_OF[name] == "modulations" and int(name.split("_")[1]) not in links:
            raise Invalid(f"'{name}': that modulation slot is not connected")
        settings[name] = encode(name, changes[name], _spec(name, settings))
    for name in changes:
        if name.startswith("filter_") and name.endswith("_model"):
            style = name.removesuffix("model") + "style"
            spec = _spec(style, settings)
            if style in settings and not spec.lo <= settings[style] <= spec.hi:
                raise Invalid(f"also set '{style}' to one of {list(spec.choices)}")
    return replace(preset, doc={**preset.doc, "settings": settings})


def warnings(preset: Preset, names: list[str]) -> list[str]:
    """Edits that will not be heard as given, because of another setting in the same preset."""
    settings, modulators, out = preset.settings, _modulators(preset), []
    for name in names:
        switch = f"{SECTION_OF[name]}_on"
        if name != switch and switch in PARAMS and not settings.get(switch):
            out.append(f"{name}: no effect while {switch} is false")
        for ending, wanted in (("frequency", (0,)), ("tempo", (1, 2, 3))):
            sync = name.removesuffix(ending) + "sync"
            if name.endswith(ending) and sync in settings and settings[sync] not in wanted:
                mode = describe(sync, settings)["value"]
                out.append(f"{name}: no effect while {sync} is {mode!r}")
        if name in modulators:
            out.append(f"{name}: also modulated by {', '.join(modulators[name])}")
    return out


def save_new(preset: Preset, path: Path) -> dict:
    """Write a NEW file and prove it: the bytes read back must decode to exactly `preset`."""
    try:
        # Vital's own compact form and key order (it scans the head of the file for the author)
        text = json.dumps(preset.doc, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        data = text.encode("utf-8")
    except (ValueError, RecursionError) as exc:
        raise Invalid("the preset holds text or numbers that cannot be written back") from exc
    if len(data) > MAX_BYTES:
        raise Invalid(f"the copy would be larger than {MAX_BYTES} bytes")
    if not path.parent.is_dir():
        raise Invalid(f"no such directory: {path.parent}")
    try:
        fh = open(path, "xb")  # x: never overwrite
    except FileExistsError as exc:
        raise Invalid(f"{path} exists; only new files are written") from exc
    except OSError as exc:
        raise Invalid(f"cannot create {path}: {exc.strerror}") from exc
    try:
        with fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if path.read_bytes() != data or parse(data).doc != preset.doc:
            raise Invalid("the written copy did not read back as expected; it was removed")
    except BaseException as exc:
        path.unlink(missing_ok=True)  # this call created it
        if isinstance(exc, OSError):
            raise Invalid(f"writing {path} failed: {exc.strerror}; nothing was kept") from exc
        raise
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
