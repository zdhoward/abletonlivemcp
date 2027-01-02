"""Optional host diagnostics."""

from typing import Annotated

from pydantic import Field, StrictBool

from ..audio_analysis import analyze
from ..audio_files import check, compare, masking
from ..errors import Invalid
from ..section import capture_metrics, capture_playing, capture_section
from ..server import _call, _control, _read, _untrusted
from .files import confined

Seconds = Annotated[float, Field(ge=0, le=86400, allow_inf_nan=False)]


def _audio_path(file: str):
    return confined(file, (".wav", ".flac"), "ABLETONLIVEMCP_AUDIO_ROOTS")


@_read
def live_check_confirmation() -> dict:
    """Test the client's Apply form without touching Live or authorizing another call."""
    return {"confirmed": True, "applied": False}


@_read
def live_analyze_audio(
    seconds: Annotated[float, Field(ge=0.5, le=30, allow_inf_nan=False)],
    file: str | None = None,
    start_seconds: Annotated[float, Field(ge=0, le=86400, allow_inf_nan=False)] = 0,
    reference: Annotated[str, Field(pattern="^[a-f0-9]{32}$")] | None = None,
    max_tap: StrictBool = False,
    metrics_only: StrictBool = False,
) -> dict:
    """Measure a WAV/FLAC in AUDIO_ROOTS, the selected AUDIO_INPUT, or max_tap during playback.
    Supply a previous snapshot for equal-duration loudness-matched band deltas. No audio saved.
    External routing and matching musical positions must be verified separately.
    metrics_only with max_tap reads levels and bands computed inside Max while the tap's
    Metrics Only switch is on. It has no LUFS, true peak, snapshot or comparison."""
    if metrics_only and (not max_tap or reference is not None):
        raise Invalid("metrics_only requires max_tap and cannot use a reference")
    if max_tap:
        if file is not None or start_seconds:
            raise Invalid("max_tap cannot be combined with file or start_seconds")
        if metrics_only:
            return _untrusted(capture_metrics(seconds))
        return _untrusted(capture_playing(seconds, reference))
    path = None
    if file is not None:
        path = _audio_path(file)
    return _untrusted(analyze(seconds, path, start_seconds, reference))


@_control
def live_analyze_section(
    start: Annotated[float, Field(ge=0, allow_inf_nan=False)],
    end: Annotated[float, Field(gt=0, allow_inf_nan=False)],
    reference: Annotated[str, Field(pattern="^[a-f0-9]{32}$")] | None = None,
) -> dict:
    """Play a stopped Arrangement range in beats and analyze one enabled Max MCP Tap.
    Allow 100 ms extra playback each side. Constant tempo, 0.5–29.75 seconds. Use the
    previous snapshot as reference for the same section. Returns metrics and a snapshot ID."""
    return _untrusted(capture_section(_call, start, end, reference))


@_read
def live_compare_audio(
    file: str,
    reference: str,
    start: Seconds = 0,
    end: Seconds | None = None,
    reference_start: Seconds = 0,
    reference_end: Seconds | None = None,
) -> dict:
    """Compare two WAV/FLAC files in AUDIO_ROOTS, whole or a window in seconds (20 min max each).
    `difference` is file minus reference after matching loudness: bands, stereo side share, crest,
    loudness range, mono loss. `alignment` finds the offset within 5 s and the polarity (positive:
    the file is later); offset null means unrelated audio. Compare like sections."""
    mine, other = _audio_path(file), _audio_path(reference)
    return _untrusted(compare(mine, other, (start, end), (reference_start, reference_end)))


@_read
def live_check_audio(
    files: Annotated[list[str], Field(min_length=1, max_length=12)],
    start: Seconds = 0,
    end: Seconds | None = None,
) -> dict:
    """Check WAV/FLAC in AUDIO_ROOTS, whole or a window in seconds. One file: problems (clipping,
    DC, silence, phase, wide sub, tonal balance), loudness, key and tempo estimates with a
    runner-up. 2-12 stems exported from the same start: which pairs share main frequency bands,
    and when. Thresholds are rules of thumb; a clash is an energy overlap, not proof of a fault."""
    paths = [_audio_path(f) for f in files]
    if len(set(paths)) != len(paths):
        raise Invalid("list each file once")
    if len(paths) == 1:
        return _untrusted(check(paths[0], start, end))
    return _untrusted(masking(paths, start, end))
