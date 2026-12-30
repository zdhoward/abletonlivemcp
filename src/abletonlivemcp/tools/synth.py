"""Toolset `synth`: read Vital presets and write edited copies, as files on the host.

Paths are confined to explicitly configured ``ABLETONLIVEMCP_VITAL_ROOTS`` directories
(os.pathsep-separated). No default roots are granted. Writes create new files only, and nothing
here loads a preset into Vital or Live.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, StrictBool

from .. import vital
from ..errors import Invalid
from ..server import _create, _read, _untrusted
from .files import confined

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
    # A colon past the drive names an NTFS stream inside another file, not a file of its own.
    if ":" in file[2:]:
        raise Invalid("'file' must not contain ':' after the drive letter")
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
