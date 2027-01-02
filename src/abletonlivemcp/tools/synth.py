"""Toolset `synth`: read Vital and Serum 2 presets and write edited copies, as files on the host.

Paths are confined to explicitly configured ``ABLETONLIVEMCP_VITAL_ROOTS`` and
``ABLETONLIVEMCP_SERUM_ROOTS`` directories (os.pathsep-separated). No default roots are granted.
Writes create new files only, and nothing here loads a preset into a synth or Live.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, StrictBool

from .. import serum, vital
from ..errors import Invalid
from ..server import _create, _read, _untrusted
from .files import confined, file_roots

Section = Literal[
    "voice", "macros", "osc_1", "osc_2", "osc_3", "sample", "filter_1", "filter_2", "filter_fx",
    "env_1", "env_2", "env_3", "env_4", "env_5", "env_6",
    "lfo_1", "lfo_2", "lfo_3", "lfo_4", "lfo_5", "lfo_6", "lfo_7", "lfo_8",
    "random_1", "random_2", "random_3", "random_4",
    "chorus", "compressor", "delay", "distortion", "eq", "flanger", "phaser", "reverb",
    "modulations",
]  # fmt: skip
Value = StrictBool | Annotated[float, Field(strict=True, allow_inf_nan=False)] | str


def _preset_path(file: str) -> Path:
    return confined(file, (".vital",), "ABLETONLIVEMCP_VITAL_ROOTS")


@_read
def live_get_vital_preset(
    file: str,
    sections: Annotated[list[Section], Field(min_length=1, max_length=36)] | None = None,
) -> dict:
    """Read a Vital synth .vital preset in VITAL_ROOTS. By default: values in human units for the
    sections in use, and what modulates them. Name `sections` (from `sections_available`) to also
    get each range or choice list. Reads the file, not a Vital loaded in Live. Vital only."""
    path = _preset_path(file)
    preset = vital.load(path)
    present = vital.available(preset)
    chosen = vital.active(preset) if sections is None else list(dict.fromkeys(sections))
    return _untrusted(
        {
            "file": str(path),
            "preset": vital.about(preset),
            "editable": preset.editable,
            "sections": vital.rows(preset, chosen, limits=sections is not None),
            "sections_available": present,
        }
    )


@_create
def live_write_vital_preset(
    source: str,
    file: str,
    changes: Annotated[dict[str, Value], Field(min_length=1, max_length=128)],
) -> dict:
    """Write an edited copy of a .vital preset to a NEW file in VITAL_ROOTS (an existing file
    refuses). `changes` maps names from live_get_vital_preset to values in the units it reports:
    number, choice name, or true/false. Everything else is preserved and the copy is verified.
    It is not loaded: the person opens it in Vital."""
    origin, path = _preset_path(source), _preset_path(file)
    if path.exists():
        raise Invalid(f"{path} exists; only new files are written")
    before = vital.load(origin)
    after = vital.edit(before, changes)
    written = vital.save_new(after, path)
    rows = []
    for name in changes:
        row = vital.describe(name, after.settings)
        old = vital.describe(name, before.settings)["value"]
        rows.append({"name": name, "before": old, "after": row["value"], "unit": row.get("unit")})
    return {
        "file": str(path),
        "source": str(origin),
        "changes": rows,
        "warnings": vital.warnings(after, list(changes)),
        "verified": True,
        "loaded_in_live": False,
        **written,
    }


def _serum_path(file: str) -> Path:
    return confined(file, (".serumpreset",), "ABLETONLIVEMCP_SERUM_ROOTS")


@_read
def live_find_serum_presets(
    query: Annotated[str, Field(max_length=200)] = "",
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
    offset: Annotated[int, Field(ge=0)] = 0,
) -> dict:
    """Find Serum preset files in SERUM_ROOTS. Every word of `query` must occur in the file name,
    folder, author, tags or description; name matches come first. Serum 1 .fxp files are found by
    name and folder only, and the other Serum tools cannot read them."""
    return _untrusted(serum.find(file_roots("ABLETONLIVEMCP_SERUM_ROOTS"), query, limit, offset))


@_read
def live_get_serum_preset(
    file: str,
    sections: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=200)]],
        Field(min_length=1, max_length=40),
    ]
    | None = None,
    compare_to: str | None = None,
) -> dict:
    """Read a Serum 2 .SerumPreset file in SERUM_ROOTS. By default: a summary of oscillators,
    filters, envelopes, LFOs, effects, macros and modulation, with only the values that differ
    from Serum's defaults. `sections` (such as Env0 or FXRack0/FX/1) returns every stored value
    and the parameter names left at default. `compare_to` returns the differences from another
    preset. Numbers are as Serum stores them, not its knob readings."""
    path = _serum_path(file)
    other = _serum_path(compare_to) if compare_to is not None else None
    preset = serum.load(path)
    result = {"file": str(path), "preset": serum.about(preset.header)}
    if other is not None:
        second = serum.load(other)
        result["other"] = {"file": str(other), "preset": serum.about(second.header)}
        result["comparison"] = serum.compare(preset, second, sections)
    elif sections is not None:
        result["stored"] = serum.stored(preset, list(dict.fromkeys(sections)))
    else:
        result["summary"] = serum.summary(preset)
        result["sections_available"] = serum.sections_available(preset.tree)
    return _untrusted(result)


@_create
def live_write_serum_preset(
    source: str,
    file: str,
    changes: Annotated[dict[str, Value], Field(max_length=128)] | None = None,
    name: Annotated[str, Field(min_length=1, max_length=200)] | None = None,
    author: Annotated[str, Field(max_length=200)] | None = None,
    description: Annotated[str, Field(max_length=2000)] | None = None,
) -> dict:
    """Write an edited copy of a .SerumPreset to a NEW file in SERUM_ROOTS (an existing file
    refuses). `changes` maps paths from live_get_serum_preset to values of the stored type: most
    are numbers, switches are 1 or 0. Ranges are not checked, so stay near values other presets
    use. It cannot add effects, modulation or wavetables. Everything else is preserved and the
    copy is verified. It is not loaded: the person opens it in Serum."""
    origin, path = _serum_path(source), _serum_path(file)
    if path.exists():
        raise Invalid(f"{path} exists; only new files are written")
    after, rows = serum.edit(serum.load(origin), changes or {}, name, author, description)
    written = serum.save_new(after, path)
    return _untrusted(
        {
            "file": str(path),
            "source": str(origin),
            "preset": serum.about(after.header),
            "changes": rows,
            "warnings": serum.warnings(after, [row["path"] for row in rows]),
            "verified": True,
            "loaded_in_live": False,
            **written,
        }
    )
