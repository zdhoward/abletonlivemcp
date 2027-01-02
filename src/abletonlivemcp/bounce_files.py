"""Cutting the recorded files of a bounce to its exact range (optional extra ``audio``)."""

from __future__ import annotations

import re
from pathlib import Path

from .audio_files import require_extra
from .errors import Invalid

BLOCK = 65536
FOLDER = "Bounces"


def _free(folder: Path, stem: str) -> Path:
    for n in range(1, 1000):
        path = folder / (f"{stem}.wav" if n == 1 else f"{stem} {n}.wav")
        if not path.exists():
            return path
    raise Invalid(f"{folder} already holds 999 files named {stem!r}")


def _stem(row: dict) -> str:
    name = "Main" if row.get("track") == "master" else str(row.get("name") or "track")
    return re.sub(r"[^\w \-]+", "_", name).strip(" _")[:60] or "track"


def cut(row: dict) -> dict:
    """Seconds ``from``..``to`` of one recorded file as a new WAV of the same format, in a
    "Bounces" folder beside the folder Live recorded into. The recording stays."""
    require_extra()
    import soundfile  # noqa: PLC0415 - optional extra

    source = Path(row["file"])
    if not source.is_file():
        raise Invalid(f"the recorded file is not there: {source}")
    folder = source.parent.parent / FOLDER
    with soundfile.SoundFile(str(source)) as stream:
        rate = stream.samplerate
        first, last = round(row["from"] * rate), round(row["to"] * rate)
        if not 0 <= first < last <= len(stream):
            raise Invalid(f"{source.name} does not hold the whole range")
        folder.mkdir(exist_ok=True)
        path, peak, left = _free(folder, _stem(row)), 0.0, last - first
        stream.seek(first)
        with soundfile.SoundFile(
            str(path), "x", rate, stream.channels, subtype=stream.subtype, format="WAV"
        ) as out:
            while left:
                block = stream.read(min(BLOCK, left), dtype="float64", always_2d=True)
                if not len(block):
                    raise Invalid(f"{source.name} ended early")
                out.write(block)
                peak = max(peak, float(abs(block).max()))
                left -= len(block)
    return {
        "track": row["track"],
        "name": row.get("name"),
        "file": str(path),
        "seconds": round((last - first) / rate, 6),
        "sample_rate": rate,
        "silent": peak == 0.0,
        "recording": str(source),
    }
