"""File comparison, checks and stem masking on synthetic audio with known answers."""

import sys

import numpy as np
import pytest
import soundfile as sf
from scipy.signal import butter, sosfilt

from abletonlivemcp.server import ToolFailure
from abletonlivemcp.tools.monitoring import live_check_audio, live_compare_audio

RATE = 44100


@pytest.fixture
def put(tmp_path, monkeypatch):
    monkeypatch.setenv("ABLETONLIVEMCP_AUDIO_ROOTS", str(tmp_path))

    def write(name, data, rate=RATE, subtype="FLOAT"):
        path = tmp_path / name
        sf.write(path, data, rate, subtype=subtype)
        return str(path)

    return write


def noise(seconds, rate=RATE, seed=1):
    return 0.05 * np.random.default_rng(seed).standard_normal(int(seconds * rate))


def sine(hz, seconds, level=0.25):
    return level * np.sin(2 * np.pi * hz * np.arange(int(seconds * RATE)) / RATE)


def problems(reply):
    return {p["problem"]: p for p in reply["problems"]}


def test_compare_finds_a_band_boost(put):
    base = sum(sine(hz, 4, 0.05) for hz in (40, 90, 180, 350, 1000, 3000, 9000))
    boosted = base + sine(3000, 4, 0.05 * (10 ** (6 / 20) - 1))
    out = live_compare_audio(put("a.wav", boosted), put("b.wav", base))["data"]["difference"]
    bands = {k: v["db"] - out["match_gain_db"] for k, v in out["matched_bands"].items()}
    assert bands.pop("2000-6000") == pytest.approx(6, abs=0.05)
    assert all(abs(v) < 0.05 for v in bands.values())
    top = out["largest_third_octaves"][0]
    assert 2500 < top["hz"] < 3500 and top["db"] > 0


def test_compare_measures_offset_polarity_and_width(put):
    x = noise(6)
    late = np.concatenate([np.zeros(RATE // 100), x[: -RATE // 100]])
    a = put("late.wav", np.stack([-late, -late], axis=1))
    out = live_compare_audio(a, put("x.wav", x))["data"]
    assert out["alignment"]["offset_ms"] == pytest.approx(10, abs=0.03)
    assert out["alignment"]["polarity"] == "inverted" and out["alignment"]["match"] > 0.99
    assert abs(out["difference"]["match_gain_db"]) < 0.05  # mono counts as both channels
    wide = put("wide.wav", np.stack([x, noise(6, seed=2)], axis=1))
    out = live_compare_audio(wide, put("x.wav", x))["data"]
    side = out["difference"]["matched_bands"]["500-2000"]["side_percent"]
    assert side == pytest.approx(50, abs=3)
    assert out["difference"]["mono_change_db"] == pytest.approx(-3, abs=0.2)
    other = live_compare_audio(put("n.wav", noise(6, seed=3)), put("x.wav", x))["data"]
    assert other["alignment"]["offset_ms"] is None


def test_loudness_and_peak_agree_with_the_short_window_meter(put):
    from abletonlivemcp import audio_analysis

    x = np.stack([noise(8), sine(997, 8)], axis=1) * np.linspace(0.2, 1, 8 * RATE)[:, None]
    row = live_check_audio([put("x.wav", x)])["data"]["file"]
    old = audio_analysis.metrics(x, RATE)
    assert row["lufs"] == pytest.approx(old["lufs"], abs=0.05)
    for name in ("sample_peak_dbfs", "estimated_true_peak_dbtp", "crest_db"):
        assert row[name] == pytest.approx(old[name], abs=0.05), name


def test_tempo_of_a_174_bpm_click(put):
    x = np.zeros(20 * RATE)
    for at in np.arange(0, 19.9, 60 / 174):
        i = int(at * RATE)
        x[i : i + 400] = noise(1)[:400] * np.linspace(8, 0, 400)
    tempo = live_check_audio([put("click.wav", x)])["data"]["tempo"]
    assert tempo["bpm"] == pytest.approx(174, abs=0.2)
    assert tempo["half_or_double_bpm"][0] == pytest.approx(87, abs=0.1)


def test_tempo_of_a_syncopated_drum_pattern(put):
    x, step = np.zeros(16 * RATE), 15 / 172
    fade = np.exp(-np.arange(4000) / 800)
    low, high = sine(60, 1, 0.8)[:4000] * fade, noise(1)[:4000] * 6 * fade
    for row, sound in (("x.........x.....", low), ("....x.......x...", high), ("x.", high / 4)):
        for i in range(int(15 / step)):
            if row[i % len(row)] == "x":
                at = int(i * step * RATE)
                x[at : at + 4000] += sound
    tempo = live_check_audio([put("drums.wav", x)])["data"]["tempo"]
    assert tempo["bpm"] == pytest.approx(172, abs=0.3)


def test_key_of_an_a_minor_loop(put):
    chords = ((57, 60, 64), (62, 65, 69), (64, 67, 71), (57, 60, 64))
    tones = [
        sum(sine(440 * 2 ** ((n - 69) / 12) * h, 1, 0.1 / h) for n in chord for h in (1, 2, 3))
        for chord in chords
    ]
    key = live_check_audio([put("am.wav", np.tile(np.concatenate(tones), 2))])["data"]["key"]
    assert key["key"] == "A minor" and abs(key["tuning_cents"]) <= 10
    assert key["runner_up"]["key"] != "A minor"


def test_check_reports_file_problems(put):
    clean = live_check_audio([put("low.wav", sine(40, 3, 0.999), subtype="PCM_16")])["data"]
    assert "clipping" not in problems(clean) and clean["tone"] is None
    clipped = np.clip(sine(220, 3, 2), -1, 1)
    clipped = np.concatenate([np.zeros(RATE), clipped])
    found = problems(live_check_audio([put("clip.wav", clipped, subtype="PCM_16")])["data"])
    assert found["clipping"]["runs"] > 1000
    assert "silence_at_start" in found and "silence_at_end" not in found
    low = sosfilt(butter(4, 80, fs=RATE, output="sos"), noise(4)) * 8
    bad = np.stack([low + 0.02, -low + 0.02], axis=1)
    found = problems(live_check_audio([put("bad.wav", bad)])["data"])
    assert {"dc_offset", "phase", "wide_sub"} <= set(found)
    shape = np.r_[0, 1 / np.sqrt(np.arange(1, 4 * RATE + 1))]  # pink, no DC
    pink = np.fft.irfft(np.fft.rfft(noise(8)) * shape) * 200
    assert not problems(live_check_audio([put("pink.wav", pink)])["data"])
    mud = pink + 2 * sosfilt(butter(2, (250, 400), "band", fs=RATE, output="sos"), pink)
    assert "muddy" in problems(live_check_audio([put("mud.wav", mud)])["data"])


def test_stems_sharing_200_hz(put):
    gate = (np.arange(8 * RATE) // (2 * RATE) == 1).astype(float)  # only seconds 2 to 4
    a = put("a.wav", sine(200, 8))
    b = put("b.wav", sine(210, 8) * gate + sine(3000, 8))
    c = put("c.wav", sine(1000, 6))
    out = live_check_audio([a, b, c])["data"]
    assert [p["stems"] for p in out["pairs"]] == [[0, 1]]
    worst = out["clashes"][0]
    assert worst["band_hz"] == "180-250"
    start, end = worst["where_seconds"][0]
    assert start == pytest.approx(2, abs=0.3) and end == pytest.approx(4, abs=0.3)


def test_refusals(put, tmp_path, monkeypatch):
    a = put("a.wav", sine(200, 2))
    outside = str(tmp_path.parent / "b.wav")
    with pytest.raises(ToolFailure, match="outside"):
        live_compare_audio(a, outside)
    with pytest.raises(ToolFailure, match="outside"):
        live_check_audio([a, outside])
    with pytest.raises(ToolFailure, match="after the file"):
        live_check_audio([a], 0, 3)
    with pytest.raises(ToolFailure, match="silent"):
        live_compare_audio(a, put("s.wav", np.zeros(RATE)))
    monkeypatch.setitem(sys.modules, "pyloudnorm", None)
    with pytest.raises(ToolFailure, match="audio extra"):
        live_check_audio([a])
