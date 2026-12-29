"""Optional host diagnostics."""

from typing import Annotated

from pydantic import Field

from ..audio_analysis import analyze
from ..server import _read, _untrusted
from .files import confined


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
) -> dict:
    """Measure a WAV/FLAC in AUDIO_ROOTS or the operator-selected AUDIO_INPUT loopback now.
    Supply a previous snapshot for equal-duration loudness-matched band deltas. No audio saved.
    External routing and matching musical positions must be verified separately."""
    path = None
    if file is not None:
        path = confined(file, (".wav", ".flac"), "ABLETONLIVEMCP_AUDIO_ROOTS")
    return _untrusted(analyze(seconds, path, start_seconds, reference))
