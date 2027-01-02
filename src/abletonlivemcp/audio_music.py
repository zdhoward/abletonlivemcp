"""Key and tempo estimates from a stream of stereo blocks. Estimates, never facts: both carry a
confidence and the next best answer."""

from __future__ import annotations

NOTES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
# Krumhansl-Kessler key profiles: how well each step fits, from the tonic. The minor one accepts
# both sevenths, which loops in natural minor need.
MAJOR = (6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88)
MINOR = (6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17)
STEPS = 10  # pitch histogram bins per semitone
SLOW, FAST = 60, 200  # BPM range


class Frames:
    """Cut a stream of blocks into overlapping frames: push() -> (count, channels, size)."""

    def __init__(self, size, hop):
        self.size, self.hop, self.rest = size, hop, None

    def push(self, x):
        import numpy as np

        if self.rest is not None:
            x = np.concatenate((self.rest, x))
        count = max(0, (len(x) - self.size) // self.hop + 1)
        self.rest = x[count * self.hop :].copy()
        if not count:
            return np.empty((0, x.shape[1], self.size), x.dtype)
        return np.lib.stride_tricks.sliding_window_view(x, self.size, axis=0)[:: self.hop][:count]


class KeyMeter:
    """Histogram of spectral peaks by pitch class, in tenths of a semitone."""

    SIZE = 4096
    LOW, HIGH = 80, 2000

    def __init__(self, rate):
        import numpy as np
        from scipy.signal import butter

        self.factor = max(1, rate // 11000)
        self.sos = butter(8, 0.8 / self.factor, output="sos") if self.factor > 1 else None
        self.state = None if self.sos is None else np.zeros((len(self.sos), 2))
        self.skip = 0
        self.frames = Frames(self.SIZE, self.SIZE // 2)
        self.window = np.hanning(self.SIZE)
        self.hz = rate / self.factor / self.SIZE
        self.histogram = np.zeros(12 * STEPS)

    def push(self, x):
        import numpy as np
        from scipy.fft import rfft
        from scipy.signal import sosfilt

        mono = x.mean(axis=1, dtype="float64")
        if self.sos is not None:
            mono, self.state = sosfilt(self.sos, mono, zi=self.state)
        kept = mono[self.skip :: self.factor]
        self.skip = (self.skip - len(mono)) % self.factor
        frames = self.frames.push(kept[:, None])[:, 0]
        if not len(frames):
            return
        size = np.abs(rfft(frames * self.window, axis=-1))
        a, b = int(self.LOW / self.hz), int(self.HIGH / self.hz)
        below, here, above = size[:, a - 1 : b - 1], size[:, a:b], size[:, a + 1 : b + 1]
        floor = np.maximum(4 * np.median(here, axis=1), 0.01 * here.max(axis=1))
        peak = (here > below) & (here >= above) & (here > np.maximum(floor, 0.01)[:, None])
        frame, at = np.nonzero(peak)
        if not len(at):
            return
        la, lb, lc = (np.log(np.maximum(v[frame, at], 1e-12)) for v in (below, here, above))
        hz = (at + a + 0.5 * (la - lc) / (la - 2 * lb + lc - 1e-12)) * self.hz
        pitch = 69 + 12 * np.log2(hz / 440)
        # High partials are mostly harmonics of other notes, so they count less.
        weight = np.sqrt(here[frame, at]) / np.maximum(hz / 250, 1)
        cell = np.round(pitch * STEPS).astype(int) % len(self.histogram)
        self.histogram += np.bincount(cell, weight, len(self.histogram))

    def result(self) -> dict | None:
        import numpy as np

        if not self.histogram.any():
            return None
        angle = np.exp(2j * np.pi * np.arange(len(self.histogram)) / STEPS)
        tuning = float(np.angle((self.histogram * angle).sum()) / (2 * np.pi))  # semitones
        turned = np.roll(self.histogram, STEPS // 2 - round(tuning * STEPS))
        chroma = turned.reshape(12, STEPS).sum(axis=1)
        if np.ptp(chroma) <= 0:
            return None
        rows = []
        for mode, profile in (("major", MAJOR), ("minor", MINOR)):
            for tonic in range(12):
                score = float(np.corrcoef(chroma, np.roll(profile, tonic))[0, 1])
                rows.append((score, tonic, mode))
        rows.sort(reverse=True)
        (best, tonic, mode), (second, other, other_mode) = rows[:2]
        confidence = "high"
        if best < 0.6 or best - second < 0.03:
            confidence = "low"
        elif best < 0.75 or best - second < 0.08:
            confidence = "medium"
        runner = {"key": f"{NOTES[other]} {other_mode}", "score": round(second, 3)}
        if mode != other_mode and (other - tonic) % 12 == (9 if mode == "major" else 3):
            runner["relation"] = "relative key, same notes"
        return {
            "key": f"{NOTES[tonic]} {mode}",
            "confidence": confidence,
            "score": round(best, 3),
            "runner_up": runner,
            "tuning_cents": round(100 * tuning),
        }


class TempoMeter:
    """Onset strength every 5 ms: the summed rise of log band energy."""

    BANDS = 24

    def __init__(self, rate):
        import numpy as np

        size = 1024 * 2 ** max(0, round(np.log2(rate / 48000)))
        hop = round(rate / 200)
        self.per_second = rate / hop
        self.frames = Frames(size, hop)
        self.window = np.hanning(size).astype("float32")
        edges = np.geomspace(40, 15000, self.BANDS + 1) * size / rate
        self.edges = np.unique(np.maximum(1, edges.round().astype(int)))
        self.last, self.rows = None, []

    def push(self, x):
        import numpy as np
        from scipy.fft import rfft

        frames = self.frames.push(x.mean(axis=1, dtype="float32")[:, None])[:, 0]
        if not len(frames):
            return
        bins = rfft(frames * self.window, axis=-1)[:, : self.edges[-1]]
        power = np.add.reduceat(bins.real**2 + bins.imag**2, self.edges[:-1], axis=1)
        level = np.log10(power + 1e-3)
        before = level[:1] if self.last is None else self.last
        rise = np.diff(np.concatenate((before, level)), axis=0)
        self.rows.append(np.maximum(rise, 0).sum(axis=1))
        self.last = level[-1:]

    def result(self) -> dict | None:
        """None for a window under 4 s or without onsets."""
        import numpy as np
        from scipy.fft import irfft, next_fast_len, rfft

        rate = self.per_second
        onset = np.concatenate(self.rows) if self.rows else np.empty(0)
        if len(onset) < 4 * rate:
            return None
        onset = np.convolve(onset, (0.25, 0.5, 0.25), "same")
        width = int(rate)
        onset = onset - np.convolve(onset, np.full(width, 1 / width), "same")
        n = next_fast_len(2 * len(onset), real=True)
        power = irfft(np.abs(rfft(onset, n)) ** 2, n)[: len(onset)]
        if power[0] <= 1e-6 * len(onset):
            return None
        power = power / power[0] * len(onset) / (len(onset) - np.arange(len(onset)))
        bpm = np.arange(SLOW, FAST + 0.1, 0.25)
        beat = 60 * rate / bpm
        # A beat repeats after 1, 2, 4 and 8 beats; 3 would favour dotted values. Half and double
        # time fit as well, so a preference around 140 BPM picks between them.
        steps = np.array([s for s in (1, 2, 4, 8) if s * 60 * rate / SLOW <= len(onset) / 2])
        on = np.interp(steps[:, None] * beat, np.arange(len(power)), power).mean(axis=0)
        score = on * np.exp(-0.5 * (np.log2(bpm / 140) / 0.7) ** 2)
        best = int(np.argmax(score))
        if score[best] <= 0:
            return None
        far = np.abs(bpm / bpm[best] - 1) > 0.04
        second = int(np.argmax(np.where(far, score, -np.inf)))
        margin = float(score[second] / score[best])
        strength = float(on[best])
        confidence = "high" if strength >= 0.3 and margin < 0.8 else "medium"
        if strength < 0.1 or margin > 0.95:
            confidence = "low"
        exact = self._refine(onset, float(bpm[best]))
        runner = {"bpm": round(float(bpm[second]), 1), "score": round(margin, 3)}
        for name, factor in (("half time", 0.5), ("double time", 2)):
            if abs(bpm[second] / (factor * bpm[best]) - 1) < 0.03:
                runner["relation"] = name
        return {
            "bpm": round(exact, 1),
            "confidence": confidence,
            "strength": round(strength, 3),
            "runner_up": runner,
            "half_or_double_bpm": [round(exact / 2, 1), round(exact * 2, 1)],
        }

    def _refine(self, onset, bpm):
        """Sharpen a tempo on up to 60 s by the phase of its first harmonics."""
        import numpy as np

        keep = int(60 * self.per_second)
        middle = max(0, (len(onset) - keep) // 2)
        onset = onset[middle : middle + keep]
        time = np.arange(len(onset)) / self.per_second
        tries = bpm * np.linspace(0.99, 1.01, 201)
        turn = -2j * np.pi * time / 60
        total = [sum(abs(onset @ np.exp(turn * h * t)) for h in (1, 2, 4)) for t in tries]
        return float(tries[int(np.argmax(total))])
