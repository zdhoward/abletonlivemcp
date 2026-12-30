"""Hook for the Vital preset scenario: a synthetic preset inside the run's private temp root.

The runner replaces ABLETONLIVEMCP_VITAL_ROOTS with that root, so no personal preset can be read
or written. Stored values are written out here instead of taken from the codec under test."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

SETTINGS = {
    "polyphony": 8.0,
    "osc_1_on": 1.0,
    "osc_1_level": 0.5,  # squared: 25 %
    "filter_1_on": 1.0,
    "filter_1_model": 0.0,
    "filter_1_style": 0.0,
    "filter_1_cutoff": 69.0,  # MIDI note 69: 440 Hz
    "env_1_attack": 1.0,  # fourth power: 1 s
    "almcp_unknown_field": 0.1234567890123,
    "modulations": [
        {"source": "lfo_2", "destination": "filter_1_cutoff"},
        {"source": "", "destination": ""},
    ],
    "wavetables": [{"name": "Wäve", "groups": []}],
    "lfos": [{"name": "Sin", "points": [0.0, 1.0]}],
    "sample": {"name": "Noise", "samples": "AAAA"},
}
PRESET = {
    "author": "ALMCP-FINAL",
    "preset_name": "ALMCP-FINAL synthetic",
    "settings": SETTINGS,
    "synth_version": "1.0.7",
    "extra": {"kept": [1, None, True]},
}
# name -> (value given, value before, unit, number Vital must store)
EDITS = {
    "filter_1_cutoff": (880.0, 440.0, "Hz", 81.0),
    "env_1_attack": (0.0625, 1.0, "s", 0.5),
    "filter_1_model": ("Ladder", "Analog", None, 2.0),
    "osc_1_on": (False, True, None, 0.0),
}


def _same(got, want) -> bool:
    if isinstance(want, bool | str):
        return type(got) is type(want) and got == want
    return isinstance(got, int | float) and abs(got - want) <= 1e-4 * max(1.0, abs(want))


def _values(reply) -> dict:
    return {row["name"]: row["value"] for rows in reply["sections"].values() for row in rows}


async def check_vital(run, case, chk):
    root = Path(run.saved["vital_root"])
    source, copy = root / "source.vital", root / "copy.vital"
    original = json.dumps(PRESET, ensure_ascii=False, separators=(",", ":")).encode()
    source.write_bytes(original)

    read = await run.h.tool("live_get_vital_preset", {"file": str(source)})
    values = _values(read)
    chk.require(read["editable"] is True, "the synthetic preset is editable")
    for name, (_, before, _, _) in EDITS.items():
        chk.require(_same(values.get(name), before), f"{name} reads {before}", repr(values))
    cutoff = next(r for r in read["sections"]["filter_1"] if r["name"] == "filter_1_cutoff")
    chk.require(cutoff.get("modulated_by") == ["lfo_2"], "modulation is reported", repr(cutoff))

    changes = {name: edit[0] for name, edit in EDITS.items()}
    args = {"source": str(source), "file": str(copy), "changes": changes}
    made = await run.h.tool("live_write_vital_preset", args)
    chk.require(
        made["verified"] is True and made["loaded_in_live"] is False,
        "the copy is verified and not claimed as loaded",
    )
    rows = {row["name"]: row for row in made["changes"]}
    for name, (after, before, unit, _) in EDITS.items():
        row = rows.get(name, {})
        chk.require(
            _same(row.get("before"), before)
            and _same(row.get("after"), after)
            and row.get("unit") == unit,
            f"{name} receipt {before} -> {after}",
            repr(row),
        )

    data = copy.read_bytes()
    chk.require(hashlib.sha256(data).hexdigest() == made["sha256"], "sha256 matches the file")
    written = json.loads(data)
    stored = written["settings"]
    for name, (_, _, _, number) in EDITS.items():
        chk.require(_same(stored[name], number), f"{name} stores {number}", repr(stored[name]))
    reverted = {**stored, **{name: SETTINGS[name] for name in EDITS}}
    chk.require({**written, "settings": reverted} == PRESET, "every other field is unchanged")
    reread = _values(await run.h.tool("live_get_vital_preset", {"file": str(copy)}))
    for name in ("filter_1_cutoff", "env_1_attack", "filter_1_model"):
        chk.require(_same(reread.get(name), changes[name]), f"{name} reads back", repr(reread))
    chk.require("osc_1_on" not in reread, "the switched-off oscillator is not listed as in use")

    outside = root.parent / f"{root.name}-outside.vital"
    bad = root / "bad.vital"
    refusals = {
        "an existing file": args,
        "a value out of range": {**args, "file": str(bad), "changes": {"env_1_attack": 1000.0}},
        "an unknown parameter": {**args, "file": str(bad), "changes": {"no_such_name": 1.0}},
        "a file outside the root": {**args, "file": str(outside)},
    }
    for what, refused in refusals.items():
        ok, detail = await run.h.expect_refusal(
            "invalid_request", "live_write_vital_preset", refused
        )
        chk.require(ok, f"{what} refuses", detail)
    chk.require(
        sorted(p.name for p in root.iterdir()) == ["copy.vital", "source.vital"]
        and not outside.exists(),
        "refused writes created nothing",
    )
    chk.require(
        source.read_bytes() == original and copy.read_bytes() == data,
        "the source and the first copy are untouched",
    )
