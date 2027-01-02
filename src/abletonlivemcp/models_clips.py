"""Batch-3 tool inputs: clips, notes, arrangement, automation, audio editing, MIDI files.

Every clip is addressed by the shared ``ClipRef`` (``{track, scene}`` or ``{track,
arrangement[, take_lane]}``). Field bounds mirror the remote validation (which re-checks all).
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from .errors import Invalid
from .models import (
    ArrangementClipAddr,
    ClipAddr,
    ClipRef,
    DevicePath,
    ExpectName,
    Index,
    TrackSel,
)
from .models import _Model as Model

Beats = Annotated[float, Field(ge=0, le=16384)]
Span = Annotated[list[float], Field(min_length=2, max_length=2)]
Name = Annotated[str, StringConstraints(max_length=256)]
# Wire budget (bridge MAX_NODES = 16384 JSON nodes per signed envelope). Worst case per item:
# a written note with all 8 fields is 17 nodes, a NoteMod 19, a read row 19, an id 1. Every
# schema-valid call then fits with margin: the largest live_edit_notes (400 adds, 200 modifies,
# 3 x 500 ids) is 12.2k nodes (74%), 400 notes over 64 new clips 7.6k, a 500-row read page 9.5k
# (a 1000-row page was 19k and failed ReplyTooLarge). Pinned through real signed framing by
# tests/test_bridge.py::test_published_note_limits_fit_full_signed_envelopes.
NOTES_PER_CALL = 400
MODS_PER_CALL = 200
IDS_PER_LIST = 500
READ_PAGE = 500
Ids = Annotated[list[Index], Field(max_length=IDS_PER_LIST)]
Quant = Literal[
    "global", "none", "8 bars", "4 bars", "2 bars", "1 bar", "1/2", "1/2t", "1/4", "1/4t",
    "1/8", "1/8t", "1/16", "1/16t", "1/32",
]  # fmt: skip
WarpMode = Literal["beats", "tones", "texture", "re_pitch", "complex", "rex", "complex_pro"]
MixerRole = Literal["volume", "panning", "send", "track_activator", "crossfader"]


class Note(Model):
    pitch: Annotated[int, Field(ge=0, le=127)]
    start_time: Beats
    duration: Annotated[float, Field(gt=0, le=16384)]
    velocity: Annotated[float, Field(ge=1, le=127)] = 100
    mute: bool = False
    probability: Annotated[float, Field(ge=0, le=1)] = 1
    velocity_deviation: Annotated[float, Field(ge=-127, le=127)] = 0
    release_velocity: Annotated[float, Field(ge=0, le=127)] = 64


Notes = Annotated[list[Note], Field(max_length=NOTES_PER_CALL)]


def check_note_total(clips) -> None:
    """A batch of new clips carries at most NOTES_PER_CALL notes in all (one bridge request)."""
    total = sum(len(c.notes or ()) for c in clips)
    if total > NOTES_PER_CALL:
        raise Invalid(
            f"the clips carry {total} notes; one call takes at most {NOTES_PER_CALL} in all "
            "(add more with live_edit_notes)"
        )


class ClipGroove(Model):
    """An existing Groove Pool entry from live_get_session(include=["groove"])."""

    index: Annotated[int, Field(strict=True, ge=0)]
    expect_name: ExpectName


class ClipFields(Model):
    """Settable clip fields; loop/markers are [start, end] (widened before narrowing)."""

    name: Name | None = None
    color_index: Annotated[int, Field(ge=0, le=69)] | None = None
    muted: bool | None = None
    groove: ClipGroove | None = None
    looping: bool | None = None
    loop: Span | None = None
    markers: Span | None = None
    launch_mode: Literal["trigger", "gate", "toggle", "repeat"] | None = None
    launch_quantization: Quant | None = None
    legato: bool | None = None
    velocity_amount: Annotated[float, Field(ge=0, le=1)] | None = None
    signature: Annotated[list[int], Field(min_length=2, max_length=2)] | None = None
    gain: Annotated[float, Field(ge=0, le=1)] | None = None
    pitch_coarse: Annotated[int, Field(ge=-48, le=48)] | None = None
    pitch_fine: Annotated[float, Field(ge=-50, le=50)] | None = None
    warping: bool | None = None
    warp_mode: WarpMode | None = None


class ClipEdit(ClipFields):
    clip: ClipRef
    expect_name: ExpectName | None = None


class NewClip(Model):
    track: Index
    scene: Index
    kind: Literal["midi", "audio"] = "midi"
    length: Annotated[float, Field(gt=0, le=1024)] = 4.0
    file: Annotated[str, StringConstraints(max_length=1024)] | None = None
    name: Name | None = None
    color_index: Annotated[int, Field(ge=0, le=69)] | None = None
    notes: Notes | None = None


class NoteMod(Model):
    note_id: Index
    pitch: Annotated[int, Field(ge=0, le=127)] | None = None
    start_time: Beats | None = None
    duration: Annotated[float, Field(gt=0, le=16384)] | None = None
    velocity: Annotated[float, Field(ge=1, le=127)] | None = None
    mute: bool | None = None
    probability: Annotated[float, Field(ge=0, le=1)] | None = None
    velocity_deviation: Annotated[float, Field(ge=-127, le=127)] | None = None
    release_velocity: Annotated[float, Field(ge=0, le=127)] | None = None


NoteMods = Annotated[list[NoteMod], Field(max_length=MODS_PER_CALL)]


class NoteRange(Model):
    pitch_from: Annotated[int, Field(ge=0, le=127)] = 0
    pitch_span: Annotated[int, Field(ge=1, le=128)] = 128
    time_from: float
    time_span: Annotated[float, Field(gt=0)]


class Transpose(Model):
    semitones: Annotated[int, Field(ge=-127, le=127)]
    ids: Ids | None = None


class Quantize(Model):
    grid: Annotated[float, Field(gt=0, le=16)]
    amount: Annotated[float, Field(ge=0, le=1)] = 1.0
    ids: Ids | None = None


class Region(Model):
    start: float
    length: Annotated[float, Field(gt=0)]
    dest: Beats
    transpose: Annotated[int, Field(ge=-127, le=127)] = 0


# ---- arrangement ------------------------------------------------------------------------------


class NewArrangementClip(Model):
    track: Index
    start: Beats
    kind: Literal["midi", "audio", "from_session"] = "midi"
    scene: Index | None = None
    replace: bool = False
    length: Annotated[float, Field(gt=0, le=1024)] = 4.0
    file: Annotated[str, StringConstraints(max_length=1024)] | None = None
    name: Name | None = None
    notes: Notes | None = None
    take_lane: Index | None = None


# The random token a reversible creation returns as rollback.receipt.
RollbackReceipt = Annotated[str, StringConstraints(min_length=1, max_length=64)]


class ArrangementEdit(ClipFields):
    clip: ArrangementClipAddr
    expect_name: ExpectName | None = None
    move_to: Beats | None = None
    to_track: Index | None = None
    end_at: Beats | None = None
    split_at: Beats | None = None


class CueEdit(Model):
    cue: Index
    action: Literal["rename", "jump", "delete"]
    name: Name | None = None


class CueAdd(Model):
    time: Beats
    name: Name | None = None


# ---- automation -------------------------------------------------------------------------------


class AutoParam(Model):
    """A device parameter (``device`` path + ``parameter`` name or index) or a mixer control."""

    device: DevicePath | None = None
    parameter: Index | Annotated[str, StringConstraints(max_length=120)] | None = None
    mixer: MixerRole | None = None
    send: Index | None = None


class Step(Model):
    time: Beats
    length: Annotated[float, Field(gt=0)]
    value: float


class Ramp(Model):
    start: Beats
    end: Beats
    from_: float = Field(alias="from")
    to: float
    steps: Annotated[int, Field(ge=2, le=256)] = 32


class Breakpoint(Model):
    time: Beats
    value: float


class Shape(Model):
    """`ramp` goes low to high once (bend -10..10 curves it); waves repeat every `cycle` beats,
    starting at `phase` (0..1) of the cycle."""

    kind: Literal["ramp", "sine", "triangle", "saw_up", "saw_down", "square"]
    low: float
    high: float
    cycle: Annotated[float, Field(gt=0, le=1024)] | None = None
    phase: Annotated[float, Field(ge=0, le=1)] = 0.0
    bend: Annotated[float, Field(ge=-10, le=10)] = 0.0


class ClipShape(Shape):
    start: Beats
    end: Beats


class AutomationEdit(Model):
    clip: ClipRef
    parameter: AutoParam
    steps: Annotated[list[Step], Field(max_length=512)] | None = None
    ramps: Annotated[list[Ramp], Field(max_length=16)] | None = None
    points: Annotated[list[Breakpoint], Field(min_length=2, max_length=3)] | None = None
    shape: ClipShape | None = None
    delete_range: Span | None = None
    clear: bool = False


class AutomationTake(Model):
    """One parameter's moves: `points` held until the next (ramp=true glides), or a `shape`."""

    track: TrackSel
    parameter: AutoParam
    points: Annotated[list[Breakpoint], Field(min_length=1, max_length=512)] | None = None
    ramp: bool = False
    shape: Shape | None = None


# ---- audio editing ----------------------------------------------------------------------------


class WarpOp(Model):
    action: Literal["add", "move", "remove"]
    beat_time: float
    sample_time: Annotated[float, Field(ge=0)] | None = None
    distance: float | None = None


__all__ = [
    "ArrangementClipAddr", "ArrangementEdit", "AutoParam", "AutomationEdit", "AutomationTake",
    "ClipAddr",
    "ClipEdit", "ClipFields", "ClipGroove", "ClipRef", "CueAdd", "CueEdit", "NewArrangementClip",
    "NewClip", "Note", "NoteMod", "NoteRange", "Quantize", "Ramp", "Region", "Step", "Transpose",
    "WarpOp",
]  # fmt: skip
