"""Short local stereo measurements. Keep metrics only, never record a file."""

from __future__ import annotations

import math
import os
import threading
import time
import uuid
from collections import OrderedDict

from .errors import Invalid

_lock = threading.Lock()
_snapshots = OrderedDict()
BANDS = (20, 60, 120, 250, 500, 2000, 6000, 16000)


def capture(sd, np, seconds):
    name = os.getenv("ABLETONLIVEMCP_AUDIO_INPUT")
    if not name or not name.strip():
        raise Invalid("Set ABLETONLIVEMCP_AUDIO_INPUT to a dedicated stereo loopback name")
    devices = [
        (i, d)
        for i, d in enumerate(sd.query_devices())
        if d["name"] == name and d["max_input_channels"] >= 2
    ]
    if len(devices) != 1:
        raise Invalid("Expected exactly one matching stereo input. No default device is used")
    index, info = devices[0]
    rate = int(info["default_samplerate"])
    check_rate(rate)
    data = np.empty((round(rate * seconds), 2), dtype="float32")
    done = threading.Event()
    count = 0
    failed = False

    def receive(block, frames, timing, status):
        nonlocal count, failed
        if status:
            failed = True
        n = min(frames, len(data) - count)
        data[count : count + n] = block[:n]
        count += n
        if count == len(data) or failed:
            done.set()
            raise sd.CallbackStop

    with sd.InputStream(
        device=index, channels=2, samplerate=rate, dtype="float32", callback=receive
    ):
        if not done.wait(seconds + 3) or failed:
            raise Invalid("Input interrupted, timed out or overflowed. Discarded capture")
    return (
        data,
        rate,
        {"input": name, "channels": [1, 2], "tap": "external routing, Live position unverified"},
    )


def check_rate(rate):
    if not 32000 <= rate <= 192000:
        raise Invalid("Expected 32–192 kHz audio")


def db(power):
    return round(10 * math.log10(power), 3) if power > 0 else None


def metrics(data, rate):
    import numpy as np
    import pyloudnorm as pyln
    from scipy.signal import resample_poly, welch

    x = data.astype("float64")
    if not np.isfinite(x).all() or np.abs(x).max() > 100:
        raise Invalid("Invalid audio samples")
    power = float(np.mean(x * x))
    peak = float(np.max(np.abs(x)))
    true = max(float(np.abs(resample_poly(ch, 4, 1)).max()) for ch in x.T)
    loudness = pyln.Meter(rate).integrated_loudness(x) if power else None
    f, spectrum = welch(x, rate, nperseg=8192, axis=0)
    spectrum = spectrum.mean(axis=1) * (f[1] - f[0])
    channels = x - x.mean(axis=0)
    left, right = channels[:, 0], channels[:, -1]
    norm = math.sqrt((left @ left) * (right @ right))
    # Compare the envelope of a repeated test phrase at 50 ms resolution.
    hop = rate // 20
    blocks = x[: len(x) // hop * hop].reshape(-1, hop, x.shape[1])
    envelope = np.mean(blocks**2, axis=(1, 2))
    # Interpolate the strongest spectral peak. A harmonic can dominate the fundamental.
    i = int(np.argmax(spectrum[1:])) + 1
    peak_hz = None
    if i < len(f) - 1 and spectrum[i] > 0:
        a, b, c = np.log(np.maximum(spectrum[i - 1 : i + 2], 1e-30))
        offset = 0.5 * (a - c) / (a - 2 * b + c) if b > max(a, c) else 0
        peak_hz = round(float(f[i] + offset * f[1]), 3)
    return {
        "dominant_peak_hz": peak_hz,
        "lufs": round(float(loudness), 3)
        if loudness is not None and math.isfinite(loudness)
        else None,
        "sample_peak_dbfs": db(peak**2),
        "estimated_true_peak_dbtp": db(true**2),
        "rms_dbfs": db(power),
        "crest_db": db(peak**2 / power) if power else None,
        "mono_change_db": db(float(np.mean(x.mean(axis=1) ** 2)) / power) if power else None,
        "mono_null": bool(power and not np.any(x.sum(axis=1))),
        "correlation": round(float((left @ right) / norm), 4) if norm and x.shape[1] == 2 else None,
        "rms_50ms_dbfs": [db(p) for p in envelope],
        "bands_dbfs": {
            f"{a}-{b}": db(spectrum[(f >= a) & (f < b)].sum())
            for a, b in zip(BANDS, BANDS[1:], strict=False)
        },
    }


def _phrase_delta(base, result, gain):
    """Compare measurements of the same phrase without inferring instrument identity."""
    old, new = base["dominant_peak_hz"], result["dominant_peak_hz"]

    def level(value, adjustment=0):
        return -100 if value is None else max(-100, value + adjustment)

    shifts = [
        abs(level(b, gain) - level(a))
        for a, b in zip(base["rms_50ms_dbfs"], result["rms_50ms_dbfs"], strict=False)
    ]
    return {
        "dominant_peak_shift_semitones": round(12 * math.log2(new / old), 2)
        if old and new
        else None,
        "matched_envelope_mae_db": round(sum(shifts) / len(shifts), 3) if shifts else None,
    }


def analyze(seconds, path, start, reference, *, acquire=None, section=None):
    try:
        import numpy as np
        import pyloudnorm  # noqa: F401 - check before starting playback
        import scipy.signal  # noqa: F401
        import soundfile as sf
    except (ImportError, OSError) as exc:
        raise Invalid("Install the audio extra for monitoring") from exc
    if not _lock.acquire(blocking=False):
        raise Invalid("An audio measurement is already in progress")
    try:
        now = time.monotonic()
        while _snapshots and now - next(iter(_snapshots.values()))[0] > 1800:
            _snapshots.popitem(last=False)
        if reference:
            if reference not in _snapshots or _snapshots[reference][1] != seconds:
                raise Invalid("Need a current reference with the same duration")
            base = _snapshots[reference][2]
            if section != _snapshots[reference][3]:
                raise Invalid("Choose a reference from the same Set, beat range and tempo")
            if base["lufs"] is None:
                raise Invalid("Cannot loudness-match silence or gated audio")
        timestamp = time.time()
        if acquire is not None:
            data, rate, source = acquire()
            if reference and _snapshots[reference][4] != (source["instance"], rate):
                raise Invalid("Tap instance or sample rate changed since the reference")
        elif path is None:
            if start:
                raise Invalid("start_seconds requires a file")
            import sounddevice as sd

            try:
                data, rate, source = capture(sd, np, seconds)
            except sd.PortAudioError as exc:
                raise Invalid("Check the selected loopback and PortAudio") from exc
        else:
            if not path.is_file():
                raise Invalid("Expected a regular audio file")
            with sf.SoundFile(path) as stream:
                rate = stream.samplerate
                check_rate(rate)
                if stream.channels not in (1, 2) or stream.format not in (
                    "WAV",
                    "WAVEX",
                    "FLAC",
                    "RF64",
                ):
                    raise Invalid("Expected mono or stereo WAV or FLAC")
                frames = round(rate * seconds)
                offset = round(start * rate)
                if offset + frames > len(stream):
                    raise Invalid("Window extends beyond the file")
                stream.seek(offset)
                data = stream.read(frames, dtype="float32", always_2d=True)
                if len(data) != frames:
                    raise Invalid("Short audio read")
                source = {"file": str(path), "start_seconds": start, "channels": stream.channels}
        result = metrics(data, rate)
        reply = {
            "snapshot": uuid.uuid4().hex,
            "source": source,
            "seconds": seconds,
            "rate": rate,
            "started_unix": timestamp,
            "metrics": result,
        }
        if reference:
            if None in (base["lufs"], result["lufs"]):
                raise Invalid("Cannot loudness-match silence or gated audio")
            gain = round(base["lufs"] - result["lufs"], 3)
            reply["comparison"] = {
                **_phrase_delta(base, result, gain),
                "reference": reference,
                "match_gain_db": gain,
                "matched_band_delta_db": {
                    band: round(level + gain - base["bands_dbfs"][band], 3)
                    if None not in (level, base["bands_dbfs"][band])
                    else None
                    for band, level in result["bands_dbfs"].items()
                },
            }
        tap = (source["instance"], rate) if section else None
        _snapshots[reply["snapshot"]] = (now, seconds, result, section, tap)
        if len(_snapshots) > 32:
            _snapshots.popitem(last=False)
        return reply
    except (ImportError, OSError, sf.LibsndfileError) as exc:
        raise Invalid(
            "Audio backend unavailable or unreadable source. Check audio extra and routing"
        ) from exc
    finally:
        _lock.release()
