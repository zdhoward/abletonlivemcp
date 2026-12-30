"""Toolset `files`: MIDI file import/export through the host SMF codec (``midi_file``).

Paths are confined to explicitly configured ``ABLETONLIVEMCP_FILE_ROOTS`` directories
(os.pathsep-separated). No default roots are granted. Export writes new files only.
"""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Annotated

from pydantic import Field

from .. import midi_file
from ..errors import Invalid
from ..models import ClipRef, Index
from ..models_clips import READ_PAGE
from ..server import _call, _create, clip_selector, issue_refs

NOTE_PAGE = READ_PAGE  # the bridge read page (a larger page cannot be encoded)
# An imported note is a 4-field row (9 JSON nodes): 1000 fit one create request at about 9k
# of the bridge's 16384 nodes (pinned by tests/test_bridge.py, worst-case floats).
IMPORT_NOTES = 1000


def file_roots(variable="ABLETONLIVEMCP_FILE_ROOTS") -> list[Path]:
    raw = os.environ.get(variable)
    if not raw or not raw.strip():
        raise Invalid(f"set {variable} to explicit allowed folders")
    roots = [Path(r) for r in raw.split(os.pathsep) if r.strip()]
    if not roots or any(not root.is_absolute() for root in roots):
        raise Invalid(f"{variable} must contain absolute folder paths")
    return [r.resolve() for r in roots]


def confined(path: str, suffixes=(".mid", ".midi"), variable="ABLETONLIVEMCP_FILE_ROOTS") -> Path:
    """Resolve a file inside an explicit root for this capability."""
    # A suffix on an NTFS alternate stream does not describe the underlying file.
    if ":" in path[2:]:
        raise Invalid("'file' must not contain ':' after the drive letter")
    p = Path(path)
    if not p.is_absolute():
        raise Invalid("'file' must be an absolute path")
    p = p.resolve()
    if p.suffix.lower() not in suffixes:
        raise Invalid(f"'file' must end with one of {list(suffixes)}")
    if not any(r in p.parents for r in file_roots(variable)):
        raise Invalid("'file' is outside the allowed roots")
    return p


def _row(n: midi_file.MidiNote) -> dict:
    return {
        "pitch": n.pitch,
        "start_time": round(n.start_time, 6),
        "duration": round(n.duration, 6),
        "velocity": float(n.velocity),
    }


@_create
def live_import_midi(
    file: str,
    track: Index,
    scene: Index | None = None,
    start: Annotated[float, Field(ge=0, le=16384)] | None = None,
    length: Annotated[float, Field(gt=0, le=1024)] | None = None,
    name: Annotated[str, Field(max_length=256)] | None = None,
) -> dict:
    """Import a .mid (SMF 0/1, all tracks merged, first 1000 notes) as a new MIDI clip: in the
    empty Session slot `scene`, or in the arrangement at `start` beats. Length defaults to the
    notes rounded up to a bar."""
    if (scene is None) == (start is None):
        raise Invalid("give exactly one of 'scene' (Session) or 'start' (arrangement)")
    path = confined(file)
    if not path.is_file():
        raise Invalid(f"no such file: {path}")
    if path.stat().st_size > midi_file.MAX_BYTES:
        raise Invalid(f"file larger than {midi_file.MAX_BYTES} bytes")
    content = midi_file.parse(path.read_bytes())
    if len(content.notes) > IMPORT_NOTES:
        content.notes, content.truncated = content.notes[:IMPORT_NOTES], True
    if not content.notes:
        raise Invalid("the file holds no notes")
    end = max(n.start_time + n.duration for n in content.notes)
    size = length or min(1024.0, max(4.0, math.ceil(end / 4.0) * 4.0))
    item = {"kind": "midi", "length": size, "notes": [_row(n) for n in content.notes]}
    if name is not None:
        item["name"] = name
    if scene is not None:
        ref = issue_refs([{"kind": "slot", "track": track, "scene": scene}])[0]
        out = _call("create_clips", {"targets": [{"ref": ref["ref"], **item}]})
    else:
        ref = issue_refs([{"kind": "track", "track": track}])[0]
        out = _call(
            "create_arrangement_clips", {"targets": [{"ref": ref["ref"], "start": start, **item}]}
        )  # noqa: E501
    out["file"] = {
        "notes": len(content.notes),
        "truncated": content.truncated,
        "format": content.format,
        "tracks": content.tracks,
        "tempo_bpm": content.tempo_bpm,
        "time_signature": content.time_signature,
    }
    return out


@_create
def live_export_midi(clip: ClipRef, file: str) -> dict:
    """Export a MIDI clip's notes (from beat 0 of the clip, Set tempo and signature) to a NEW
    .mid file (SMF 0; an existing file refuses). The file is written only after every page
    came from one snapshot of the same clip, unchanged until the last page."""
    path = confined(file)
    clip_selector(clip)
    if path.exists():
        raise Invalid(f"{path} exists; export writes new files only")
    if not path.parent.is_dir():
        raise Invalid(f"no such directory: {path.parent}")
    window = {**clip.model_dump(exclude_none=True), "time_from": 0.0, "time_span": 16384.0}
    page = _call("get_notes", {**window, "limit": NOTE_PAGE})
    if page["total"] > midi_file.MAX_NOTES:
        raise Invalid(f"the clip holds more than {midi_file.MAX_NOTES} notes")
    notes = list(page["notes"])
    while page["cursor"] is not None:  # the remote refuses a replaced or edited clip
        page = _call("get_notes", {**window, "limit": NOTE_PAGE, "cursor": page["cursor"]})
        notes += page["notes"]
    session = _call("session_info")
    sig = session.get("signature")
    audible = [n for n in notes if not n.get("mute")]
    data = midi_file.encode(
        audible, tempo_bpm=session.get("tempo"), time_signature=tuple(sig) if sig else None
    )
    with open(path, "xb") as fh:  # x: never overwrite
        fh.write(data)
    skipped = len(notes) - len(audible)
    return {"file": str(path), "notes": len(audible), "muted_skipped": skipped, "bytes": len(data)}
