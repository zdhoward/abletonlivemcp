"""Host monitoring tests. No physical input, Live or project files."""

import json

import numpy as np
import pytest
import soundfile as sf

from abletonlivemcp import audio_analysis as aa
from abletonlivemcp.errors import Invalid
from abletonlivemcp.server import ToolFailure
from abletonlivemcp.tools.monitoring import live_analyze_audio

RATE = 48000


def test_matched_windows(tmp_path, monkeypatch):
    monkeypatch.setenv("ABLETONLIVEMCP_AUDIO_ROOTS", str(tmp_path))
    wave = 0.25 * np.sin(2 * np.pi * 80 * np.arange(RATE) / RATE)
    path = tmp_path / "windows.wav"
    sf.write(path, np.concatenate([wave, wave / 2]), RATE, subtype="FLOAT")
    a = live_analyze_audio(1, str(path))["data"]
    b = live_analyze_audio(1, str(path), 1, a["snapshot"])["data"]
    assert a["metrics"]["sample_peak_dbfs"] == pytest.approx(-12.041, abs=0.001)
    assert b["comparison"]["match_gain_db"] == pytest.approx(6.02, abs=0.01)
    assert abs(b["comparison"]["matched_band_delta_db"]["60-120"]) < 0.01
    assert b["comparison"]["matched_envelope_mae_db"] < 0.01
    assert b["comparison"]["dominant_peak_shift_semitones"] == 0
    sf.write(path, np.tile(wave[::2], 2), RATE, subtype="FLOAT")
    c = live_analyze_audio(1, str(path), 0, a["snapshot"])["data"]
    assert c["comparison"]["dominant_peak_shift_semitones"] == pytest.approx(12, abs=0.1)
    assert list(tmp_path.iterdir()) == [path]
    with pytest.raises(Invalid, match="duration"):
        aa.analyze(0.5, path, 0, a["snapshot"])
    with pytest.raises(Invalid, match="beyond"):
        aa.analyze(1, path, 1.5, None)
    with pytest.raises(ToolFailure, match="outside"):
        live_analyze_audio(1, str(tmp_path.parent / "other.wav"))


def test_mono_null_silence_and_invalid():
    x = np.sin(2 * np.pi * 100 * np.arange(RATE) / RATE)
    result = aa.metrics(np.stack((x, -x), axis=1), RATE)
    assert result["mono_null"] and result["correlation"] == -1
    assert result["mono_change_db"] is None
    silent = aa.metrics(np.zeros((RATE, 2)), RATE)
    assert silent["lufs"] is None and silent["rms_dbfs"] is None
    json.dumps(silent, allow_nan=False)
    with pytest.raises(Invalid):
        aa.metrics(np.full((RATE, 2), np.nan), RATE)


def test_no_default_input(monkeypatch):
    monkeypatch.delenv("ABLETONLIVEMCP_AUDIO_INPUT", raising=False)
    with pytest.raises(Invalid, match="loopback"):
        aa.capture(None, np, 1)


def test_dedicated_input(monkeypatch):
    monkeypatch.setenv("ABLETONLIVEMCP_AUDIO_INPUT", "tap")

    class Backend:
        class CallbackStop(Exception):
            pass

        def query_devices(self):
            return [{"name": "tap", "default_samplerate": RATE, "max_input_channels": 2}]

        def InputStream(self, device, channels, samplerate, dtype, callback):
            assert device == 0 and channels == 2
            with pytest.raises(self.CallbackStop):
                callback(np.zeros((RATE, 2)), RATE, None, False)
            from contextlib import nullcontext

            return nullcontext()

    backend = Backend()
    data, rate, source = aa.capture(backend, np, 0.5)
    assert len(data) == rate // 2 and source["input"] == "tap"
    devices = backend.query_devices()
    monkeypatch.setattr(backend, "query_devices", lambda: devices * 2)
    with pytest.raises(Invalid, match="exactly one"):
        aa.capture(backend, np, 1)
