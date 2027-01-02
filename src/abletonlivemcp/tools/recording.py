"""Toolset `recording`: live_record (session/arrangement record, overdub, capture) and
live_bounce (a beat range of Main or tracks to audio files)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from .. import bounce_files
from ..errors import Invalid
from ..models import TrackSel
from ..models_control import RecordAction
from ..server import _call, _control, _create, _generation, _untrusted


@_control
def live_record(
    action: RecordAction,
    value: bool | None = None,
    length: Annotated[float | None, Field(gt=0, le=1024)] = None,
    destination: Literal[0, 1, 2] | None = None,
) -> dict:
    """Recording controls (unverified on Live 12.2). session_record / arrangement_record /
    overdub take `value`; turning one on needs `length` (beats, <= 8 s; one at a time) and
    returns an operation that restores the switches, launch point and play state. capture_midi
    (`destination` 0 auto, 1 session, 2 arrangement), capture_and_insert_scene."""
    params: dict = {"action": action, "generation": _generation()}
    for key, val in (("value", value), ("length", length), ("destination", destination)):
        if val is not None:
            params[key] = val
    return _call("record", params)


@_create
def live_bounce(
    start: Annotated[float, Field(ge=0)] | None = None,
    end: Annotated[float, Field(gt=0)] | None = None,
    tracks: Annotated[list[TrackSel], Field(min_length=1, max_length=16)] | None = None,
    operation: str | None = None,
) -> dict:
    """Bounce beats start..end to WAV files: Main (the default, as `master`) and/or tracks as
    stems after their mixer. Live has no export for scripts, so the range plays once in real time
    (at most 10 min, audible) into temporary tracks that are deleted again. Needs a stopped
    transport and no armed track. Returns an operation. When live_get_operation says ready, call
    again with only `operation` to cut the exact range into the project's "Bounces" folder
    (needs the files permission and the audio extra)."""
    if operation is not None:
        if (start, end, tracks) != (None, None, None):
            raise Invalid("give 'operation' alone")
        return _untrusted({"files": _cut(operation)})
    if start is None or end is None:
        raise Invalid("give 'start' and 'end' in beats, or the 'operation' to save")
    params = {"start": start, "end": end, "generation": _generation()}
    params["tracks"] = tracks or ["master"]
    return _untrusted(_call("bounce", params))


def _cut(operation: str) -> list[dict]:
    done = _call("operation", {"operation": operation})
    result = done.get("result") or {}
    if done.get("state") != "ready" or "files" not in result:
        detail = result.get("code") or done.get("error") or ""
        raise Invalid(f"that bounce is {done.get('state')}, nothing to save {detail}".strip())
    rows = []
    for row in result["files"]:
        try:
            if "file" not in row:
                raise Invalid(row.get("error", "nothing was recorded"))
            rows.append(bounce_files.cut(row))
        except (Invalid, OSError, RuntimeError) as exc:  # the other stems still count
            rows.append({"track": row.get("track"), "error": str(exc)[:300]})
    return rows
