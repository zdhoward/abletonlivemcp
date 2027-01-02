"""Toolset `automation`: Session-clip envelopes, and track automation recorded in real time.
Live returns no envelope for Arrangement clips (P-10 on 12.2 and 12.4.17), so those refuse and
name live_record_automation."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

from .. import chain
from ..errors import Invalid
from ..models import ClipRef, ResponseFormat
from ..models_clips import AutomationEdit, AutomationTake, AutoParam, Span
from ..server import _call, _overwrite, _read, clip_selector, issue_refs, unsupported

ARRANGEMENT = (
    "Live gives scripts no envelope on Arrangement clips (checked on 12.2 and 12.4.17). For parts "
    "already on the timeline use live_record_automation: it plays the range once and records the "
    "moves as track automation, leaving the clips alone. For a new part, write the automation on "
    "a Session clip and copy it with live_create_arrangement_clips(from_session=<scene>)"
)


def param_selector(track, p: AutoParam) -> dict:
    if (p.mixer is None) == (p.device is None or p.parameter is None):
        raise Invalid("parameter: give either {device, parameter} or {mixer[, send]}")
    if p.mixer is not None:
        sel = {"kind": "mixer_param", "track": track, "role": p.mixer}
        if p.mixer == "send":
            if p.send is None:
                raise Invalid("parameter.send is required for mixer 'send'")
            sel["send"] = p.send
        return sel
    index = p.parameter
    if isinstance(index, str):  # a name: resolve it on the device, like live_set_device_parameters
        head, rows = chain.read_parameters(_call, {"track": track, "path": list(p.device)})
        cls = (head or {}).get("class_name")
        index = chain.resolve_parameter(rows, index, cls)["index"]
    return {"kind": "param", "track": track, "path": p.device, "parameter": index}


def _session_only(clip) -> None:
    if clip_selector(clip)["kind"] != "clip":
        raise unsupported("arrangement automation", ARRANGEMENT)


@_read
def live_get_automation(
    clip: ClipRef,
    parameter: AutoParam,
    sample_times: list[float] | None = None,
    response_format: ResponseFormat = "concise",
) -> dict:
    """One Session clip's envelope for a parameter: events and value_at_time samples (16
    evenly spaced, or sample_times beats). concise omits the event list."""
    _session_only(clip)
    sel = param_selector(clip.track, parameter)
    params = {**clip.model_dump(exclude_none=True), "parameter": sel}
    if sample_times is not None:
        params["sample_times"] = sample_times
    out = _call("get_automation", params)
    if response_format == "concise":
        out.pop("events", None)
    return out


@_overwrite
def live_set_automation(targets: list[AutomationEdit]) -> dict:
    """Write Session-clip automation (Arrangement: then live_create_arrangement_clips
    from_session): optional clear, delete_range [start,end], then steps [{time,length,value}]
    and ramps [{start,end,from,to,steps}] (value in the parameter's raw min..max).
    Alternatively points [{time,value}] (2-3, increasing) creates linear segments over the full
    clip (requires clear=true); a middle point tunes the shape.
    Live retains coincident boundary guard events. No native Bezier curvature setter exists.
    Points cannot mix with steps/ramps.
    Readback samples and actual event counts per item."""
    for t in targets:
        _session_only(t.clip)
    sels = [clip_selector(t.clip) for t in targets]
    sels += [param_selector(t.clip.track, t.parameter) for t in targets]
    refs = issue_refs(sels)
    n = len(targets)
    items = []
    for t, clip_ref, param_ref in zip(targets, refs[:n], refs[n:], strict=True):
        body = t.model_dump(exclude_none=True, by_alias=True, exclude={"clip", "parameter"})
        items.append(
            {
                "kind": clip_ref["kind"],
                "ref": clip_ref["ref"],
                "param": param_ref["ref"],
                "param_kind": param_ref["kind"],
                **body,
            }
        )
    return _call("set_automation", {"targets": items})


@_overwrite
def live_record_automation(
    start: Annotated[float, Field(ge=0)],
    end: Annotated[float, Field(gt=0)],
    targets: Annotated[list[AutomationTake], Field(min_length=1, max_length=16)],
) -> dict:
    """Write Arrangement track automation (volume, pan, sends, device parameters) over existing
    clips by playing beats start..end once (<= 30 s, audible) and recording the moves. Each
    target holds its points' values [{time,value}] (song beats, raw min..max), or glides between
    them with ramp=true; at `end` the parameter goes back to what it was. Needs a stopped
    transport and no armed track. Steps land up to ~0.1 s early. Returns an operation: poll
    live_get_operation. Restores playhead, loop and record switches."""
    refs = issue_refs([param_selector(t.track, t.parameter) for t in targets])
    items = [
        {
            "ref": ref["ref"],
            "kind": ref["kind"],
            "points": [p.model_dump() for p in t.points],
            "ramp": t.ramp,
        }
        for t, ref in zip(targets, refs, strict=True)
    ]
    return _call("record_automation", {"start": start, "end": end, "targets": items})


__all__ = ["Span", "live_get_automation", "live_record_automation", "live_set_automation"]
