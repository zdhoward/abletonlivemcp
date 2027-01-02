"""Session tools: handshake/diagnostics, session state (song extras included), transport, undo."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BeforeValidator, Field

from .. import engineering, server
from ..errors import Invalid
from ..install import packaged_identity
from ..models import TrackSel
from ..models_clips import Span
from ..models_control import (
    Bpm,
    Groove,
    Link,
    Loop,
    Quantization,
    Scale,
    SessionSection,
    Signature,
    TransportAction,
)
from ..server import _call, _control, _generation, _overwrite, _read, _read_back, _untrusted


@_read
def live_hello(
    term: Annotated[str, Field(max_length=100)] | None = None, detail: bool = False
) -> dict:
    """Handshake: protocol, Live version, build id, variant, generation, read_only and
    dev_probes, dialogs, CPU, toolsets, capability_report: the abilities that refuse
    (detail=true: all). script: its build vs this host's; warning when they differ.
    Call first. Optional term maps mixing vocabulary (e.g. mix bus) to Live functions."""
    out = {**_call("hello"), "toolsets": server.toolsets()}
    report = out.get("capability_report") or {}
    states = [row.get("state") for row in report.values()]
    out["capability_counts"] = {s: states.count(s) for s in sorted(set(states), key=str)}
    if not detail:
        works = ("supported", "unverified")
        out["capability_report"] = {k: v for k, v in report.items() if v.get("state") not in works}
    if term is not None:
        out["engineering"] = engineering.lookup(term)
    out["script"] = script = compare_script(out.get("script"))
    if not script["match"]:
        out["warning"] = (
            "The Remote Script running in Live is not the one this host ships "
            f"(script {script['version']} {script['build']}, host {script['host_version']} "
            f"{script['host_build']}). Run abletonlivemcp-install, then restart Live."
        )
    return out


def compare_script(reported) -> dict:
    """The Remote Script's reported identity next to the packaged copy's. An older script that
    does not report one counts as a mismatch."""
    reported = reported if isinstance(reported, dict) else {}
    version, build = packaged_identity()
    script = {
        "version": str(reported.get("version", "unknown")),
        "build": str(reported.get("build", "unknown")),
        "host_version": version,
        "host_build": build,
    }
    script["match"] = (script["version"], script["build"]) == (version, build)
    return script


@_read
def live_get_session(include: list[SessionSection] | None = None) -> dict:
    """Session state: tempo, signature, counts, plus sections (default all): transport, loop
    and punch, scale, groove pool, quantization, Link, extras (count-in, tuning; read-only),
    selection, undo, cues. Names are untrusted data."""
    return _untrusted(_call("get_session", {"include": include} if include else {}))


@_overwrite
def live_set_session(
    tempo: Bpm | None = None,
    signature: Signature | None = None,
    metronome: bool | None = None,
    loop: Loop | None = None,
    scale: Scale | None = None,
    groove: Groove | None = None,
    quantization: Quantization | None = None,
    link: Link | None = None,
    count_in: int | None = None,
) -> dict:
    """Set tempo (BPM), signature [num, den], metronome, loop/punch (beats), scale, groove
    (amount, swing, pool amounts), quantization (Live enum indices), Link. All validated
    before any write; each value is read back. count_in is read-only on Live 12.2."""
    if count_in is not None:
        raise server.unsupported("count_in", "Live 12.2 has no count-in setter (P-22)")
    params: dict = {"tempo": tempo, "signature": signature, "metronome": metronome}
    if loop is not None:
        fields = loop.model_dump(exclude_none=True)
        punch = {k[6:]: fields.pop(k) for k in ("punch_in", "punch_out") if k in fields}
        params.update(loop=fields or None, punch=punch or None)
    if scale is not None:
        params["scale"] = scale.model_dump(exclude_none=True)
    if groove is not None:
        params.update(groove_amount=groove.amount, swing_amount=groove.swing)
        if groove.pool:
            params["grooves"] = [g.model_dump(exclude_none=True) for g in groove.pool]
    if quantization is not None:
        params.update(
            clip_trigger_quantization=quantization.clip_trigger,
            midi_recording_quantization=quantization.midi_recording,
        )
    if link is not None:
        params.update(link_enabled=link.enabled, link_start_stop_sync=link.start_stop_sync)
    params = {k: v for k, v in params.items() if v is not None}
    if not params:
        raise Invalid("give at least one field to set")
    return _untrusted(_call("set_session", {**params, "generation": _generation()}))


@_control
def live_transport(action: TransportAction, beats: float | None = None) -> dict:
    """Transport: play, stop, continue, stop_all_clips, jump_to/jump_by (`beats`), cue jumps,
    tap_tempo, nudge, back_to_arranger. Returns the state read after Live settles.
    Clips and scenes: live_launch."""
    if action in ("jump_to", "jump_by") and beats is None:
        raise Invalid(f"{action} needs 'beats'")
    params = {"action": action, "generation": _generation()}
    if beats is not None:
        params["beats"] = beats
    reply = _call("transport", params)
    state, verification = _read_back("get_session", {"include": ["transport"]})
    if verification is not None:
        return {**reply, "settled": None, "verification": verification}
    keys = ("is_playing", "current_song_time", "tempo")
    return {**reply, "settled": {k: state.get(k) for k in keys}}


MAX_METER_TRACKS = 15  # the bridge meters 16, and Main always takes one
MAX_METER_SECONDS = 30.0  # of one range
MAX_METER_SECTIONS = 24


def _without_main(tracks):
    """Main is always metered, so naming it must not use up a place."""
    return [t for t in tracks if t != "master"] if isinstance(tracks, list) else tracks


@_control
def live_meter_range(
    start: Annotated[float, Field(ge=0)] | None = None,
    end: Annotated[float, Field(gt=0)] | None = None,
    tracks: Annotated[
        list[TrackSel], Field(max_length=MAX_METER_TRACKS), BeforeValidator(_without_main)
    ]
    | None = None,
    min_samples: Annotated[int, Field(ge=2, le=100)] = 5,
    sections: Annotated[list[Span], Field(min_length=1, max_length=MAX_METER_SECTIONS)]
    | None = None,
    timeline: bool = False,
) -> dict:
    """Play beats start..end once (<= 30 s, so at most BPM / 2 beats; audible) and sample the
    output meters of up to 15 `tracks` plus Main together. Or `sections` [[start, end], ...]
    (<= 120 s), played in turn. Needs a stopped transport, no recording.
    Returns an operation: poll live_get_operation. ready = result.measurement(s): peak and mean
    per track, timeline=true adds levels over time; failed = result.rejected. Restores playhead,
    launch point and loop. Samples Live's 0..1 meters at ~10 Hz; *_db_approx estimates."""
    if (sections is None) == (start is None or end is None):
        raise Invalid("give start and end, or sections")
    session = _call("session_info")
    tempo = session["tempo"]
    spans = [(start, end)] if sections is None else sections
    for a, b in spans:
        seconds = (b - a) * 60.0 / tempo
        if seconds > MAX_METER_SECONDS:
            raise Invalid(
                f"the range is {seconds:.1f} s at {tempo:g} BPM; at most {MAX_METER_SECONDS:g} s, "
                f"which is {int(tempo * MAX_METER_SECONDS / 60)} whole beats at this tempo"
            )
    params: dict = {"tracks": tracks or [], "min_samples": min_samples}
    if sections is None:
        params.update(start=start, end=end)
    else:
        params["sections"] = [{"start": a, "end": b} for a, b in sections]
    if timeline:
        params["timeline"] = True
    return _call("meter_range", {**params, "generation": session["generation"]})


@_control
def live_undo(
    action: Literal["undo", "redo"] = "undo", steps: Annotated[int, Field(ge=1, le=10)] = 1
) -> dict:
    """Undo or redo 1..10 steps of Live's history (most tool writes are one step). Stops early
    when history runs out; reports done/requested."""
    return _call("undo", {"action": action, "steps": steps, "generation": _generation()})
