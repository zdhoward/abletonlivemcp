"""Sample search on small synthetic files."""

import os
import struct
import time

import pytest

from abletonlivemcp import samples
from abletonlivemcp.server import ToolFailure
from abletonlivemcp.tools.library import live_find_samples


def wav(seconds, extra=b"", fill=0):
    data = bytes([fill]) * int(8000 * seconds)
    body = b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 8000, 8000, 1, 8)
    body += extra + b"data" + struct.pack("<I", len(data)) + data
    return b"RIFF" + struct.pack("<I", len(body)) + body


def acid(beats, bpm, root, flags=2):
    return b"acid" + struct.pack("<IIHHfIHHf", 24, flags, root, 0, 0, beats, 4, 4, bpm)


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("ABLETONLIVEMCP_SAMPLE_ROOTS", str(tmp_path))
    monkeypatch.setattr(samples, "_cache", {})
    for name, data in {
        "Pack/Bass/reese_174_F#min.wav": wav(2.5),
        "Pack/Drums/kick hard.wav": wav(0.25, fill=1),
        "Other/kick copy.wav": wav(0.25, fill=1),
        "Other/break.wav": wav(3, acid(8, 160.0, 57)),
        "Other/notes.txt": b"kick",
    }.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return tmp_path


def names(**filters):
    rows = live_find_samples(**filters)["data"]["samples"]
    return [os.path.basename(r["file"]) for r in rows]


def test_words_and_filters(root):
    assert names(query="pack kick") == ["kick hard.wav"]
    assert names(kind="one_shot") == ["kick copy.wav", "kick hard.wav"]
    assert names(kind="loop", bpm=[170, 176]) == ["reese_174_F#min.wav"]
    assert names(key="Gb minor") == ["reese_174_F#min.wav"] and names(key="F# major") == []
    assert names(seconds=[2, 2.75]) == ["reese_174_F#min.wav"]
    row = live_find_samples(query="break")["data"]["samples"][0]
    assert (row["seconds"], row["kind"], row["bpm"], row["key"]) == (3.0, "loop", 160.0, "A")


def test_newest_duplicates_and_cache(root):
    out = live_find_samples(duplicates=True)["data"]
    assert out["complete"] and [g["count"] for g in out["duplicates"]] == [2]
    fresh = root / "Other" / "fresh.wav"
    fresh.write_bytes(wav(1))
    later = time.time() + 60
    os.utime(fresh, (later, later))
    assert "fresh.wav" not in names()
    assert names(newest=True, refresh=True, limit=1) == ["fresh.wav"]


@pytest.mark.parametrize(
    ("stem", "expected"),
    [
        ("LBL_120_synth_loop_Cmaj", (120, "C major", "loop")),
        ("pad 87.5bpm Eb minor", (87.5, "D# minor", "loop")),
        ("140_G_lead", (140, "G", "loop")),
        ("Kick A", (None, None, None)),
        ("snare_101", (None, None, None)),
        ("one-shot_stab_Dm_90", (None, "D minor", "one_shot")),
    ],
)
def test_names(stem, expected):
    bpm, key, kind = samples.parse_name(stem, "Samples")
    assert (bpm, samples.key_name(key), kind) == expected


def test_aiff_loop_header(tmp_path):
    rate = struct.pack(">HQ", 16383 + 12, 8000 << 51)  # 8000 Hz as an 80-bit float
    body = b"AIFFCOMM" + struct.pack(">IHIH", 18, 1, 16000, 8) + rate
    body += b"basc" + struct.pack(">IIIHHHHH", 84, 1, 4, 57, 1, 4, 4, 0) + bytes(66)
    path = tmp_path / "x.aif"
    path.write_bytes(b"FORM" + struct.pack(">I", len(body)) + body)
    sample = samples.Sample(str(path), path.name, "", path.stat().st_size, 0, tmp_path)
    assert samples.read_header(sample) == {
        "seconds": 2.0, "kind": "loop", "key": (9, "minor"), "bpm": 120.0,
    }  # fmt: skip


def test_refusals(root, monkeypatch):
    with pytest.raises(ToolFailure, match="lowest"):
        live_find_samples(bpm=[180, 170])
    with pytest.raises(ToolFailure, match="key must"):
        live_find_samples(key="H")
    monkeypatch.delenv("ABLETONLIVEMCP_SAMPLE_ROOTS")
    with pytest.raises(ToolFailure, match="SAMPLE_ROOTS"):
        live_find_samples()
