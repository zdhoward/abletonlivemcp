"""Compare and check whole WAV/FLAC files on the host.

A file is read in blocks and only running sums are kept, so memory does not grow with its length
beyond small per-frame rows. A mono file is measured as it plays in Live: the same signal on both
channels. Needs the ``audio`` extra, imported only when a tool runs.
"""

from __future__ import annotations

import math
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from .audio_analysis import BANDS, check_rate, db
from .audio_music import Frames, KeyMeter, TempoMeter
from .errors import Invalid

BLOCK = 1 << 18
MIN_SECONDS, MAX_SECONDS = 0.5, 1200
SILENCE = 0.001  # -60 dBFS
# Finer than BANDS at the same outer edges, so a clash names a useful EQ range.
MASK_EDGES = (
    20, 60, 90, 120, 180, 250, 350, 500, 700, 1000, 1400, 2000, 2800, 4000, 6000, 9000, 16000,
)  # fmt: skip
CELL = 0.25  # seconds per masking time step
THIRDS = tuple(1000 * 2 ** (i / 3) for i in range(-16, 13))  # 25 Hz .. 16 kHz
ALIGN_SECONDS, ALIGN_LAG = 20, 5


def require_extra() -> None:
    try:
        import numpy  # noqa: F401
        import pyloudnorm  # noqa: F401
        import scipy.signal  # noqa: F401
        import soundfile  # noqa: F401
    except (ImportError, OSError) as exc:
        raise Invalid(
            'This tool needs the audio extra: pip install "zx-ableton-live-mcp[audio]"'
        ) from exc


@contextmanager
def _open(path: Path):
    import soundfile as sf

    if not path.is_file():
        raise Invalid(f"no such file: {path}")
    try:
        with sf.SoundFile(path) as stream:
            check_rate(stream.samplerate)
            if stream.channels not in (1, 2) or stream.format not in (
                "WAV", "WAVEX", "FLAC", "RF64",
            ):  # fmt: skip
                raise Invalid(f"expected mono or stereo WAV or FLAC: {path}")
            yield stream
    except sf.LibsndfileError as exc:
        raise Invalid(f"unreadable audio file: {path}") from exc


def _window(stream, start: float, end: float | None) -> tuple[int, int]:
    rate = stream.samplerate
    first = round(start * rate)
    last = len(stream) if end is None else round(end * rate)
    if last > len(stream):
        raise Invalid(f"the window ends after the file ({len(stream) / rate:.3f} s)")
    if last - first < MIN_SECONDS * rate:
        raise Invalid(f"the window must hold at least {MIN_SECONDS} s of the file")
    if last - first > MAX_SECONDS * rate:
        raise Invalid(f"the window is over {MAX_SECONDS} s; give start and end")
    return first, last


def _stereo(x):
    import numpy as np

    if not np.isfinite(x).all() or np.abs(x).max(initial=0) > 100:
        raise Invalid("the file holds invalid audio samples")
    return np.repeat(x, 2, axis=1) if x.shape[1] == 1 else x


class SpectrumMeter:
    """Power of left, right and their product per frequency bin, and mask-band power per frame."""

    def __init__(self, rate):
        import numpy as np
        from scipy.signal import get_window

        self.size = 8192 * 2 ** max(0, round(math.log2(rate / 48000)))
        self.frames = Frames(self.size, self.size // 2)
        self.window = get_window("hann", self.size).astype("float32")
        self.freqs = np.fft.rfftfreq(self.size, 1 / rate)
        self.edges = np.searchsorted(self.freqs, MASK_EDGES)
        self.scale = 2 / (self.size * float(np.sum(self.window.astype("float64") ** 2)))
        self.sums = np.zeros((3, len(self.freqs)))
        self.count, self.rows = 0, []

    def push(self, x):
        import numpy as np
        from scipy.fft import rfft

        frames = self.frames.push(x)
        if not len(frames):
            return
        bins = rfft(frames * self.window, axis=-1)
        left, right = bins[:, 0], bins[:, 1]
        pl, pr = (left.real**2 + left.imag**2, right.real**2 + right.imag**2)
        cross = left.real * right.real + left.imag * right.imag
        self.sums += [p.sum(axis=0, dtype="float64") for p in (pl, pr, cross)]
        self.count += len(frames)
        both = (pl + pr)[:, : self.edges[-1]] / 2
        self.rows.append(np.add.reduceat(both, self.edges[:-1], axis=1) * self.scale)

    def band(self, low, high):
        """(mean channel power, share of it in the side signal) between two frequencies."""
        a, b = self.freqs.searchsorted((low, high))
        left, right, cross = self.sums[:, a:b].sum(axis=1) * self.scale / self.count
        power = float(left + right) / 2
        side = (power - float(cross)) / 2  # mean square of (L - R) / 2
        return power, (min(1.0, max(0.0, side / power)) if power > 0 else None)


class LevelMeter:
    """Loudness, peaks, DC, channel relation, silence at the ends and flat-topped peaks."""

    CONTEXT = 64  # samples kept on each side so that block edges do not ring

    def __init__(self, rate):
        import numpy as np
        from pyloudnorm.iirfilter import IIRfilter

        stages = (
            IIRfilter(4.0, 1 / math.sqrt(2), 1500.0, rate, "high_shelf"),
            IIRfilter(0.0, 0.5, 38.0, rate, "high_pass"),
        )
        self.sos = np.array([[*s.b, *s.a] for s in stages])
        self.state = np.zeros((2, 2, 2))
        self.rate, self.step = rate, round(rate / 10)
        self.rest = np.empty((0, 2))
        self.tenths = []  # K-weighted power per 100 ms, channels summed
        self.sum, self.products = np.zeros(2), np.zeros((2, 2))
        self.peak = self.true_peak = 0.0
        self.tail, self.count = None, 0
        self.first = self.last = None
        self.flats = []  # (level, start seconds, samples) arrays

    def push(self, x):
        import numpy as np
        from scipy.signal import sosfilt

        wide = x.astype("float64")
        self.sum += wide.sum(axis=0)
        self.products += wide.T @ wide
        size = np.abs(x).max(axis=1)
        self.peak = max(self.peak, float(size.max()))
        loud = np.flatnonzero(size > SILENCE)
        if len(loud):
            self.first = self.count + int(loud[0]) if self.first is None else self.first
            self.last = self.count + int(loud[-1])
        weighted, self.state = sosfilt(self.sos, wide, axis=0, zi=self.state)
        weighted = np.concatenate((self.rest, weighted**2))
        whole = len(weighted) // self.step * self.step
        rows = weighted[:whole].reshape(-1, self.step, 2)
        self.tenths.append(rows.mean(axis=1).sum(axis=1))
        self.rest = weighted[whole:].copy()
        for channel in x.T:
            self._flat(channel)
        c = self.CONTEXT
        if self.tail is None:
            self.tail = np.repeat(x[:1], 2 * c, axis=0)
        joined = np.concatenate((self.tail, x))
        self._oversample(joined)
        self.tail = joined[-2 * c :].copy()
        self.count += len(x)

    def _oversample(self, x):
        import numpy as np
        from scipy.signal import resample_poly

        inner = slice(4 * self.CONTEXT, -4 * self.CONTEXT)
        for channel in x.T:
            up = resample_poly(channel, 4, 1)[inner]
            self.true_peak = max(self.true_peak, float(np.abs(up).max(initial=0)))

    def _flat(self, x):
        """Runs of 3+ equal samples at the block's peak, entered or left by a clear step. The step
        keeps the rounded top of a clean low note out."""
        import numpy as np

        peak = float(np.abs(x).max())
        if peak < 0.01:
            return
        same = (x[1:] == x[:-1]) & (np.abs(x[1:]) >= 0.98 * peak)
        change = np.diff(np.concatenate(([0], same.view("int8"), [0])))
        a, b = np.flatnonzero(change == 1), np.flatnonzero(change == -1)  # run is x[a..b]
        step = np.maximum(
            np.abs(x[a] - x[np.maximum(a - 1, 0)]),
            np.abs(x[b] - x[np.minimum(b + 1, len(x) - 1)]),
        )
        keep = (b - a >= 2) & (step >= 2e-4)
        if keep.any():
            a, b = a[keep], b[keep]
            self.flats.append(np.stack((np.abs(x[a]), (self.count + a) / self.rate, b - a + 1)))

    def finish(self):
        import numpy as np

        if self.tail is not None:
            self._oversample(np.pad(self.tail, ((0, self.CONTEXT), (0, 0)), "edge"))
        self.tenths = np.concatenate(self.tenths)
        self.true_peak = max(self.true_peak, self.peak)

    def flat_tops(self):
        import numpy as np

        if not self.flats:
            return None
        level, time, samples = np.concatenate(self.flats, axis=1)
        keep = level >= 0.98 * self.peak
        if samples[keep].sum() < 6:
            return None
        return {
            "runs": int(keep.sum()),
            "samples": int(samples[keep].sum()),
            "first_seconds": [round(float(t), 3) for t in np.sort(time[keep])[:3]],
        }


def _lufs(power):
    import numpy as np

    return -0.691 + 10 * np.log10(np.maximum(power, 1e-20))


def _sliding(tenths, count):
    import numpy as np

    return np.convolve(tenths, np.full(count, 1 / count), "valid")


def loudness(tenths) -> dict:
    """Gated integrated loudness (ITU-R BS.1770) and the spread of 3 s loudness (EBU Tech 3342)."""
    import numpy as np

    blocks = _sliding(tenths, 4)
    blocks = blocks[_lufs(blocks) > -70]
    integrated = low = high = top = None
    if len(blocks):
        blocks = blocks[_lufs(blocks) > _lufs(blocks.mean()) - 10]
        integrated = round(float(_lufs(blocks.mean())), 2)
    if len(tenths) >= 30:
        short = _sliding(tenths, 30)
        short = short[_lufs(short) > -70]
        if len(short):
            top = round(float(_lufs(short.max())), 2)
            short = short[_lufs(short) > _lufs(short.mean()) - 20]
            low, high = np.percentile(_lufs(short), (10, 95))
    return {
        "lufs": integrated,
        "short_term_max_lufs": top,
        "short_term_range_lu": None if low is None else round(float(high - low), 2),
    }


def scan(path: Path, start=0.0, end=None, *, levels=True, music=False) -> SimpleNamespace:
    """One pass over a window of a file with the requested meters."""
    with _open(path) as stream:
        first, last = _window(stream, start, end)
        rate = stream.samplerate
        out = SimpleNamespace(
            path=path, start=first / rate, seconds=(last - first) / rate, rate=rate,
            channels=stream.channels, spectrum=SpectrumMeter(rate),
            levels=LevelMeter(rate) if levels else None,
            key=KeyMeter(rate) if music else None, tempo=TempoMeter(rate) if music else None,
        )  # fmt: skip
        meters = [m for m in (out.spectrum, out.levels, out.key, out.tempo) if m is not None]
        stream.seek(first)
        left = last - first
        while left:
            x = stream.read(min(BLOCK, left), dtype="float32", always_2d=True)
            if not len(x):
                raise Invalid(f"the file ended early: {path}")
            left -= len(x)
            x = _stereo(x)
            for meter in meters:
                meter.push(x)
    if levels:
        out.levels.finish()
    return out


def _round(value, digits=2):
    return None if value is None else round(float(value), digits)


def _names(edges):
    return [f"{a}-{b}" for a, b in zip(edges, edges[1:], strict=False)]


def _level(power):
    """dBFS, or None below -90 where a band holds only leakage or dither."""
    value = db(power)
    return None if value is None or value < -90 else round(value, 2)


def describe(s) -> dict:
    """The numbers of one scanned window."""
    m = s.levels
    power = float(m.products.trace()) / 2
    left, right = float(m.products[0, 0]), float(m.products[1, 1])
    cross = float(m.products[0, 1])
    bands = {}
    for name, a, b in zip(_names(BANDS), BANDS, BANDS[1:], strict=False):
        p, side = s.spectrum.band(a, b)
        level = _level(p)
        bands[name] = {
            "dbfs": level,
            "side_percent": None if level is None else _round(100 * side, 1),
        }
    return {
        "file": str(s.path),
        "start": _round(s.start, 3),
        "end": _round(s.start + s.seconds, 3),
        "rate": s.rate,
        "channels": s.channels,
        **loudness(m.tenths),
        "sample_peak_dbfs": _round(db(m.peak**2)),
        "estimated_true_peak_dbtp": _round(db(m.true_peak**2)),
        "crest_db": _round(db(m.peak**2 / (power / m.count))) if power else None,
        "correlation": _round(cross / math.sqrt(left * right), 3) if left and right else None,
        "mono_change_db": _round(db(max(0.0, (power + cross) / 2) / power)) if power else None,
        "bands": bands,
    }


def _minus(a, b):
    return None if a is None or b is None else round(a - b, 2)


def _thirds(s):
    """Third-octave levels in dB (-120 floor), up to what the sample rate holds."""
    rows = []
    for hz in THIRDS:
        if hz * 2 ** (1 / 6) < s.rate / 2:
            power, _ = s.spectrum.band(hz * 2 ** (-1 / 6), hz * 2 ** (1 / 6))
            rows.append((hz, 10 * math.log10(max(power, 1e-12))))
    return rows


def compare(path, reference, window=(0.0, None), reference_window=(0.0, None)) -> dict:
    """Differences are always file minus reference."""
    require_extra()
    a, b = scan(path, *window), scan(reference, *reference_window)
    mine, other = describe(a), describe(b)
    if mine["lufs"] is None or other["lufs"] is None:
        raise Invalid("cannot match loudness: a window is silent or below -70 LUFS")
    gain = round(other["lufs"] - mine["lufs"], 2)
    bands = {}
    for name, row in mine["bands"].items():
        level, ref = row["dbfs"], other["bands"][name]
        bands[name] = {
            "db": None if level is None else _minus(level + gain, ref["dbfs"]),
            "side_percent": _minus(row["side_percent"], ref["side_percent"]),
        }
    thirds = [
        {"hz": round(hz), "db": round(x + gain - y, 1)}
        for (hz, x), (_, y) in zip(_thirds(a), _thirds(b), strict=False)
        if min(x, y) > -90 and abs(x + gain - y) >= 1
    ]
    thirds.sort(key=lambda row: -abs(row["db"]))
    fields = ("short_term_range_lu", "crest_db", "correlation", "mono_change_db")
    return {
        "file": mine,
        "reference": other,
        "difference": {
            "match_gain_db": gain,
            "true_peak_after_match_dbtp": round(mine["estimated_true_peak_dbtp"] + gain, 2),
            **{f: _minus(mine[f], other[f]) for f in fields},
            "matched_bands": bands,
            "largest_third_octaves": thirds[:6],
        },
        "alignment": align(a, b),
    }


def _excerpt(s, start, seconds):
    """Mono excerpt without DC; the left channel when the two channels cancel."""
    with _open(s.path) as stream:
        stream.seek(round((s.start + start) * s.rate))
        x = _stereo(stream.read(round(seconds * s.rate), dtype="float64", always_2d=True))
    mono = x.mean(axis=1)
    if mono @ mono < 0.01 * (x[:, 0] @ x[:, 0]):
        mono = x[:, 0]
    return mono - mono.mean()


def align(a, b) -> dict:
    """Cross-correlate the loudest shared 20 s of ``a`` with ``b`` within 5 s either way."""
    import numpy as np
    from scipy.fft import irfft, next_fast_len, rfft
    from scipy.signal import resample_poly

    shared = min(a.seconds, b.seconds)
    length = min(ALIGN_SECONDS, shared)
    sums = np.concatenate(([0], np.cumsum(a.levels.tenths)))
    width = min(int(length * 10), len(sums) - 1)
    usable = max(1, min(len(sums) - width, int((shared - length) * 10) + 1))
    start = int(np.argmax(sums[width : width + usable] - sums[:usable])) / 10
    begin = max(0.0, start - ALIGN_LAG)
    x = _excerpt(a, start, length)
    y = _excerpt(b, begin, min(b.seconds, start + length + ALIGN_LAG) - begin)
    if a.rate != b.rate:
        common = math.gcd(a.rate, b.rate)
        y = resample_poly(y, a.rate // common, b.rate // common)
    n = next_fast_len(len(x) + len(y), real=True)
    product = irfft(rfft(y, n) * np.conj(rfft(x, n)), n)
    shift = round((begin - start) * a.rate)
    limit = ALIGN_LAG * a.rate
    k = np.arange(max(1 - len(x), -limit - shift), min(len(y), limit - shift + 1))
    lo, hi = np.maximum(0, -k), np.minimum(len(x), len(y) - k)
    k, lo, hi = (v[hi - lo >= min(len(x), len(y)) / 2] for v in (k, lo, hi))
    ex, ey = (np.concatenate(([0], np.cumsum(v * v))) for v in (x, y))
    energy = (ex[hi] - ex[lo]) * (ey[hi + k] - ey[lo + k])
    match = product[k] / np.sqrt(np.maximum(energy, 1e-4 * ex[-1] * ey[-1] + 1e-30))
    size, lag = np.abs(match), k + shift
    top = float(size.max(initial=0))
    if top < 0.3:
        return {
            "match": round(top, 3),
            "offset_ms": None,
            "polarity": None,
            "note": "no clear match within 5 s: different or heavily changed material",
        }
    inner = np.r_[True, size[1:] >= size[:-1]] & np.r_[size[:-1] >= size[1:], True]
    peaks = np.flatnonzero(inner & (size >= 0.9 * top))
    near = peaks[size[peaks] >= 0.98 * top]
    best = near[np.argmin(np.abs(lag[near]))]  # a repeating part matches at many offsets

    def row(i):
        return {
            "match": round(float(size[i]), 3),
            # lag counts how much later the reference is; report the file against the reference
            "offset_ms": round(-1000 * int(lag[i]) / a.rate, 3) + 0.0,
            "polarity": "same" if match[i] > 0 else "inverted",
        }

    others = peaks[np.abs(lag[peaks] - lag[best]) > a.rate / 1000]
    others = others[np.argsort(-size[others], kind="stable")][:2]
    return {**row(best), "other_matches": [row(i) for i in others]}


# ---- one file -------------------------------------------------------------------------------

# name, region in Hz, dB over the file's own spectral slope that is worth a look
REGIONS = (
    ("boomy", 60, 130, 6),
    ("muddy", 200, 500, 4),
    ("harsh", 2000, 5000, 4),
    ("sibilant", 6000, 10000, 5),
)


def tone(s) -> dict | None:
    """Each region against a straight line (dB per octave) fitted to the rest of the spectrum."""
    import numpy as np

    hz, level = (np.array(v) for v in zip(*_thirds(s), strict=True))
    used = (hz > 40) & (hz < 12500)
    hz, level = np.log2(hz[used]), level[used]
    if (level > level.max() - 45).mean() < 0.8:
        return None  # a single sound: a slope through mostly empty bands means nothing
    out = {"slope_db_per_octave": round(float(np.polyfit(hz, level, 1)[0]), 2), "over_slope_db": {}}
    for name, low, high, _ in REGIONS:
        inside = (hz >= math.log2(low)) & (hz <= math.log2(high))
        line = np.polyval(np.polyfit(hz[~inside], level[~inside], 1), hz[inside])
        out["over_slope_db"][name] = round(float((level[inside] - line).mean()), 1)
    return out


def _problems(s, row, balance):
    m = s.levels
    found = []

    def add(problem, detail, **extra):
        found.append({"problem": problem, "detail": detail, **extra})

    if m.first is None:
        add("silent", "nothing above -60 dBFS")
        return found
    flat = m.flat_tops()
    if flat and m.peak >= 0.98:
        add("clipping", "flat-topped peaks at full scale", **flat)
    elif flat:
        add("flat_tops", "flat peaks below full scale: clipped earlier, or a square wave", **flat)
    if m.true_peak > 1:
        add("true_peak_over", f"{row['estimated_true_peak_dbtp']} dBTP can clip on playback")
    dc = [float(v) / m.count for v in m.sum]
    if max(map(abs, dc)) > 0.002:
        add("dc_offset", "mean per channel, 1.0 = full scale", value=[round(v, 4) for v in dc])
    lead, trail = m.first / s.rate, (m.count - 1 - m.last) / s.rate
    if lead > 0.5:
        add("silence_at_start", f"{lead:.3f} s below -60 dBFS")
    if trail > 0.5:
        add("silence_at_end", f"{trail:.3f} s below -60 dBFS")
    left, right = (float(v) for v in m.products.diagonal())
    change = -math.inf if row["mono_change_db"] is None else row["mono_change_db"]
    if min(left, right) < 1e-6 * max(left, right):
        add("one_channel_silent", "only one channel carries sound")
    else:
        if change < -4 or row["correlation"] < -0.1:
            add("phase", "loses level in mono", mono_change_db=row["mono_change_db"],
                correlation=row["correlation"])  # fmt: skip
        ratio = 10 * math.log10(left / right)
        if abs(ratio) > 3:
            add("unbalanced", f"the {'left' if ratio > 0 else 'right'} channel is "
                f"{abs(ratio):.1f} dB louder")  # fmt: skip
    sub, side = s.spectrum.band(20, 120)
    total, _ = s.spectrum.band(20, 16000)
    if sub > 0.001 * total and side > 0.1:
        add("wide_sub", f"{100 * side:.0f}% of the energy below 120 Hz is in the side signal")
    if row["lufs"] is not None and row["lufs"] < -30:
        add("very_quiet", f"{row['lufs']} LUFS")
    for name, low, high, limit in REGIONS if balance else ():
        over = balance["over_slope_db"][name]
        if over >= limit:
            add(name, f"{low}-{high} Hz is {over} dB over the file's own slope")
    return found


def check(path, start=0.0, end=None) -> dict:
    require_extra()
    s = scan(path, start, end, music=True)
    row, balance = describe(s), tone(s)
    m = s.levels
    return {
        "mode": "check",
        "file": row,
        "problems": _problems(s, row, balance),
        "silence_seconds": None
        if m.first is None
        else [round(m.first / s.rate, 3), round((m.count - 1 - m.last) / s.rate, 3)],
        "tone": balance,
        "key": s.key.result(),
        "tempo": s.tempo.result(),
    }


# ---- stems ----------------------------------------------------------------------------------


def _cells(s, count):
    """Mask-band power per time cell (cells, bands)."""
    import numpy as np

    rows = np.concatenate(s.spectrum.rows).astype("float64")
    size = s.spectrum.size
    at = (((np.arange(len(rows)) * size / 2 + size / 2) / s.rate) / CELL).astype(int)
    out = np.zeros((count, rows.shape[1]))
    np.add.at(out, at, rows)
    return out / np.maximum(np.bincount(at, minlength=count), 1)[:, None]


def _ranges(hit, start):
    """The three longest stretches in seconds, bridging gaps of one cell, in time order."""
    import numpy as np

    at = np.flatnonzero(hit)
    groups = np.split(at, np.flatnonzero(np.diff(at) > 2) + 1)
    groups = sorted(groups, key=lambda g: g[0] - g[-1])[:3]
    return [
        [round(start + g[0] * CELL, 2), round(start + (g[-1] + 1) * CELL, 2)]
        for g in sorted(groups, key=lambda g: g[0])
    ]


def masking(paths, start=0.0, end=None) -> dict:
    """A cell counts when a band is main content of both stems (within 15 dB of each stem's own
    level then) and the two are within 20 dB of each other."""
    import numpy as np

    require_extra()
    stems = [scan(p, start, end, levels=False) for p in paths]
    count = int(max(s.seconds for s in stems) / CELL) + 1
    cells = np.stack([_cells(s, count) for s in stems])  # stem, cell, band
    total = cells.sum(axis=2, keepdims=True)
    active = total > np.maximum(1e-6, 1e-4 * total.max(axis=1, keepdims=True))
    share = np.where(active, cells / np.maximum(total, 1e-30), 0)
    main = share > 10**-1.5
    names = _names(MASK_EDGES)
    clashes, pairs = [], []
    for i in range(len(stems)):
        for j in range(i + 1, len(stems)):
            ratio = 10 * np.log10(np.maximum(cells[i], 1e-30) / np.maximum(cells[j], 1e-30))
            hit = main[i] & main[j] & (np.abs(ratio) <= 20)
            weight = np.where(hit, np.sqrt(share[i] * share[j]), 0).sum(axis=0) / count
            if not hit.any():
                continue
            pairs.append({
                "stems": [i, j],
                "score": round(100 * float(weight.sum()), 1),
                "worst_band_hz": names[int(np.argmax(weight))],
            })  # fmt: skip
            for band in np.flatnonzero(hit.any(axis=0)):
                at = hit[:, band]
                gap = float(ratio[at, band].mean())
                clashes.append({
                    "stems": [i, j],
                    "band_hz": names[band],
                    "score": round(100 * float(weight[band]), 1),
                    "percent_of_time": round(100 * float(at.mean()), 1),
                    "louder": i if gap >= 0 else j,
                    "louder_by_db": round(abs(gap), 1),
                    "where_seconds": _ranges(at, start),
                })  # fmt: skip
    for rows in (pairs, clashes):
        rows.sort(key=lambda row: -row["score"])
    return {
        "mode": "masking",
        "stems": [
            {"stem": i, "file": str(s.path), "end": round(s.start + s.seconds, 3)}
            for i, s in enumerate(stems)
        ],
        "pairs": pairs[:10],
        "clashes": clashes[:12],
        "clashes_found": len(clashes),
    }
