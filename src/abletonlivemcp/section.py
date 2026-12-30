"""Receive the opt-in MCP Tap over loopback during one verified meter operation."""

import math
import os
import socket
import struct
import threading
import time

from .audio_analysis import BANDS, check_rate, db
from .errors import Invalid
from .max_device import PORT

MAX_PREROLL = 2.0  # seconds, the length of the tap's ring buffer
QUIET = 0.3  # seconds without new audio before a capture counts as over
DRAIN = 5.0  # most seconds to spend on queued audio, however steadily it arrives


HOST_FLAGS = 26  # plugsync~ validity bits the tap needs
POSITION_WRAP = 2**23  # tap.js wraps its frame position here
LEVEL_FIELDS = 24
REBUILD = (
    "Build a new copy with python -m abletonlivemcp.max_device <empty folder>, then replace "
    "the loaded device"
)


def decode(packet):
    """Return (kind, identity, values) for the flat OSC messages emitted by tap.js.
    Max may encode ints as floats."""
    try:
        split = packet.index(b"\0")
        address = packet[:split]
        if address in (b"/almcp/idle", b"/almcp/audio", b"/almcp/error"):
            raise Invalid(f"This MCP Tap is outdated and needs a rebuild. {REBUILD}")
        start = (split + 4) & ~3
        end = packet.index(b"\0", start)
        types = packet[start:end]
        if not types.startswith(b",") or set(types[1:]) - set(b"if"):
            raise ValueError
        values = struct.unpack(">" + types[1:].decode("ascii"), packet[(end + 4) & ~3 :])
        n = len(values)
        if not all(map(math.isfinite, values)):
            raise ValueError
        identity, rest = values[:2], values[2:]
        if address == b"/almcp/2/idle" and n == 3:
            return "idle", identity, rest
        if address == b"/almcp/2/audio" and 10 <= n <= 520 and n % 2 == 0:
            return "audio", identity, rest
        if address == b"/almcp/2/levels" and n == LEVEL_FIELDS:
            return "levels", identity, rest
        if address == b"/almcp/2/error" and n == 5:
            raw, beat, flags = rest
            raise Invalid(
                f"Live gave MCP Tap unusable timing: tempo field {raw:g} at {identity[1]:g} Hz, "
                f"PPQ {beat:g}, flags {int(flags)} (needs {HOST_FLAGS})"
            )
    except Invalid:
        raise  # Invalid is a ValueError. Keep its explanation
    except (ValueError, struct.error):
        pass
    raise Invalid("Invalid MCP Tap packet")


def tempo_unit(raw, rate):
    """Name the unit of plugsync~'s tempo outlet. The two ranges never overlap."""
    if 20 <= raw <= 999:
        return "bpm"
    if 60 * rate / 1000 <= raw <= 60 * rate / 19.9:
        return "samples_per_beat"
    return "unusable"


class Timing:
    """Compare what the host claims about tempo with how far PPQ moves per recorded frame."""

    def __init__(self, rate):
        self.rate = rate
        self.first = self.last = None
        self.progress_frames = 0
        self.progress_beats = 0.0
        self.issues = []

    def issue(self, name):
        if name not in self.issues:
            self.issues.append(name)

    def add(self, frame, beat, spb, raw, flags, buffer_rate):
        if self.first is None:
            self.first = (frame, beat)
            self.spb, self.raw = spb, raw
            self.flags, self.buffer_rate = int(flags), int(buffer_rate)
        elif beat < self.last[1]:
            # PPQ can wrap in a loop. Exclude only the discontinuous interval.
            self.issue("ppq_loop_or_jump")
        else:
            self.progress_frames += frame - self.last[0]
            self.progress_beats += beat - self.last[1]
        self.last = (frame, beat)
        if int(flags) & HOST_FLAGS != HOST_FLAGS:
            self.issue("host_flags_incomplete")
        if tempo_unit(raw, self.rate) == "unusable":
            self.issue("tempo_unusable")
        if abs(raw - self.raw) > abs(self.raw) * 0.0001:
            self.issue("tempo_changed")

    def report(self):
        """Call once, when the window is complete."""
        frames, beats = self.progress_frames, self.progress_beats
        measured = None
        if frames > 0 and beats > 0:
            measured = 60 * self.rate * beats / frames
            # Poll jitter at both ends limits how precisely a short window can measure tempo.
            tolerance = 0.005 + 0.07 * self.rate / frames
            if self.spb > 0 and abs(measured * self.spb / (60 * self.rate) - 1) > tolerance:
                self.issue("ppq_disagrees_with_tempo")
        elif frames > 0:
            self.issue("ppq_not_advancing")
        return {
            "tempo_field": round(self.raw, 4),
            "tempo_unit": tempo_unit(self.raw, self.rate),
            "samples_per_beat": round(self.spb, 3) or None,
            "measured_bpm": round(measured, 3) if measured else None,
            "ppq": [round(self.first[1], 4), round(self.last[1], 4)],
            "flags": self.flags,
            "dsp_rate": self.rate,
            "buffer_rate": self.buffer_rate,
            "issues": self.issues,
        }


class Window:
    def __init__(self, identity, start, end, tempo):
        import numpy as np

        self.identity = identity
        self.rate = int(identity[1])
        check_rate(self.rate)
        self.spb = self.rate * 60 / tempo
        self.start = start
        self.data = np.empty((round((end - start) * self.spb), 2), dtype="float32")
        self.count = 0
        self.sequence = 0
        self.first = None
        self.drift = 0.0
        self.timing = Timing(self.rate)

    def receive(self, packet):
        import numpy as np

        if self.count == len(self.data):
            return  # nothing sent after the section can change it
        kind, identity, values = decode(packet)
        if identity != self.identity:
            raise Invalid("Multiple taps or rate changed. Enable exactly one MCP Tap")
        if kind == "levels":
            raise Invalid("MCP Tap is sending metrics. Turn its Metrics Only switch off")
        if kind == "idle":
            if self.sequence:
                raise Invalid("Tap stopped before the section ended")
            return
        seq, beat, spb, raw, flags, buffer_rate, *audio = values
        if seq != self.sequence:
            raise Invalid(
                f"Tap packet gap or reordering: expected packet {self.sequence}, received {seq:g}"
            )
        if abs(spb - self.spb) > self.spb * 0.0001:
            raise Invalid(
                f"Tap tempo differs from the expected {60 * self.rate / self.spb:.3f} BPM: "
                f"{spb:g} samples per beat at {self.rate} Hz, tempo field {raw:g}"
            )
        self.sequence += 1
        if self.first is None:
            self.first = beat
            self.offset = round((self.start - beat) * self.spb)
            if self.offset < 0:
                raise Invalid(self.late_start())
            if self.offset > self.rate * MAX_PREROLL:
                raise Invalid(
                    f"Tap audio began at beat {beat:g}, too far before beat {self.start:g}. "
                    "Check that playback starts at the section and retry"
                )
            self.frames = 0
        drift = abs((beat - self.first) * self.spb - self.frames) / self.rate
        if drift > 0.035:
            raise Invalid(
                f"Tap clock drift exceeded 35 ms at beat {beat:g} ({1000 * drift:.1f} ms). "
                "Check for a loop, a jump or a tempo change"
            )
        self.drift = max(self.drift, drift)
        self.timing.add(self.frames, beat, spb, raw, flags, buffer_rate)
        skip = max(0, self.offset - self.frames)
        self.frames += len(audio) // 2
        samples = np.asarray(audio, dtype="float32").reshape(-1, 2)[skip:]
        n = min(len(samples), len(self.data) - self.count)
        self.data[self.count : self.count + n] = samples[:n]
        self.count += n

    def late_start(self):
        """Missing audio is reported, never padded with silence."""
        advice = (
            "Beat 0 has no earlier bars to play in from, so the tap must already be listening: "
            "keep Stream on for a second with playback stopped, then retry. If it repeats, "
            "rebuild MCP Tap in an empty folder and reload it"
            if self.start == 0
            else "Retry, or choose an earlier start"
        )
        return (
            f"The first {-1000 * self.offset / self.rate:.1f} ms of the section are missing "
            f"from the tap. {advice}"
        )

    def finish(self, operation):
        result = operation.get("result") or {}
        if (
            operation.get("state") != "ready"
            or result.get("status") != "complete"
            or not result.get("measurement")
        ):
            reason = result.get("rejected", {}).get("code", operation.get("state"))
            raise Invalid(f"Range measurement rejected ({reason}). Inspect live_get_operation")
        if self.count != len(self.data):
            raise Invalid("Incomplete tap coverage. Allow playback beyond the section end")
        return (
            self.data,
            self.rate,
            {
                "tap": "MCP Tap",
                "instance": self.identity[0],
                "first_packet_beat": self.first,
                "max_clock_drift_ms": round(1000 * self.drift, 3),
                "timing": self.timing.report(),
                "operation": operation["operation"],
                "meters": result["measurement"],
                "restored": result.get("restored"),
            },
        )


class Receiver(threading.Thread):
    """Feed a window from the socket while the caller waits on the much slower bridge."""

    def __init__(self, sock, window):
        super().__init__(name="mcp-tap", daemon=True)
        self.sock, self.window = sock, window
        self.failure = None
        self.halt = threading.Event()

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_):
        self.halt.set()
        self.join()

    def run(self):
        while not self.halt.is_set():
            try:
                self.window.receive(self.sock.recv(4096))
            except TimeoutError:
                continue
            except Invalid as exc:
                self.failure = exc
                return
            except Exception as exc:  # noqa: BLE001 - reported by the calling thread
                self.failure = Invalid(f"MCP Tap receiver failed ({type(exc).__name__}: {exc})")
                return

    def settle(self):
        """Wait for queued audio while it keeps arriving, up to DRAIN seconds in total."""
        seen, quiet = self.window.sequence, time.monotonic() + QUIET
        limit = time.monotonic() + DRAIN
        while self.is_alive() and self.window.count < len(self.window.data):
            if self.window.sequence != seen:
                seen, quiet = self.window.sequence, time.monotonic() + QUIET
            elif time.monotonic() >= quiet:
                return
            if time.monotonic() >= limit:
                self.failure = Invalid(
                    f"Tap audio still incomplete after a {DRAIN:g} s drain "
                    f"({self.window.count} of {len(self.window.data)} frames)"
                )
                return
            time.sleep(0.005)


def listen(sock, call, session, start, end):
    deadline = time.monotonic() + 1.5
    sock.settimeout(0.05)
    identity = None
    while time.monotonic() < deadline:
        try:
            kind, source, values = decode(sock.recv(4096))
        except TimeoutError:
            continue
        if kind == "idle" and values[0]:
            raise Invalid("Turn the tap's Metrics Only switch off to analyze a section")
        if kind != "idle" or (identity and source != identity):
            raise Invalid("Stop playback and enable only one MCP Tap")
        if identity is None:
            identity = source
            deadline = time.monotonic() + 0.15
    if not identity:
        raise Invalid(
            "No MCP Tap heartbeat. Build with python -m abletonlivemcp.max_device "
            "<folder>, load MCP Tap and enable Stream on one track"
        )
    bpm = session["tempo"]
    window = Window(identity, start, end, bpm)
    # Use guard time for Max scheduler jitter, then crop using actual host PPQ.
    margin = bpm / 600
    with Receiver(sock, window) as receiver:
        receipt = call(
            "meter_range",
            {
                "generation": session["generation"],
                "tracks": [],
                "start": max(0, start - margin),
                "end": end + margin,
                "min_samples": 3,
            },
        )
        token = receipt["operation"]["operation"]
        deadline = time.monotonic() + 55
        # Poll to the end even after a bad capture, so Live's transport cleanup finishes.
        while (op := call("operation", {"operation": token}))["state"] == "pending":
            if time.monotonic() >= deadline:
                raise Invalid(f"Range still unresolved. Check operation {token} before retrying")
            time.sleep(0.15)
        if op["state"] == "ready":
            receiver.settle()
    if receiver.failure:
        raise Invalid(f"{receiver.failure} (operation {token})") from receiver.failure
    return window.finish(op)


def require_tap():
    if os.getenv("ABLETONLIVEMCP_MAX_TAP") != "1":
        raise Invalid("Set ABLETONLIVEMCP_MAX_TAP=1 to enable local MCP Tap measurements")


def streaming_window(sock, seconds):
    """Join a playing tap mid-stream. Never start the transport or claim matched bar positions."""
    sock.settimeout(0.25)
    deadline = time.monotonic() + seconds + 2
    window = None
    while time.monotonic() < deadline:
        try:
            packet = sock.recv(4096)
        except TimeoutError as exc:
            raise Invalid("No active MCP Tap stream") from exc
        if window is None:
            kind, identity, values = decode(packet)
            if kind == "idle":
                raise Invalid("MCP Tap is idle. Start playback or use live_analyze_section")
            if kind == "levels":
                raise Invalid(
                    "MCP Tap is sending metrics. Pass metrics_only=true or turn its "
                    "Metrics Only switch off"
                )
            seq, beat, spb, raw = values[:4]
            rate = identity[1]
            check_rate(rate)
            if tempo_unit(spb, rate) != "samples_per_beat":
                raise Invalid(
                    f"Invalid tap tempo: {spb:g} samples per beat at {rate:g} Hz, "
                    f"tempo field {raw:g}"
                )
            window = Window(identity, beat, beat + seconds * rate / spb, rate * 60 / spb)
            window.sequence = seq
        window.receive(packet)
        if window.count == len(window.data):
            return (
                window.data,
                window.rate,
                {
                    "tap": "MCP Tap, ongoing playback, position not matched",
                    "instance": window.identity[0],
                    "first_packet_beat": window.first,
                    "max_clock_drift_ms": round(1000 * window.drift, 3),
                    "timing": window.timing.report(),
                },
            )
    raise Invalid("MCP Tap timed out")


class Levels:
    """Add up measurements made in Max, counting every recorded frame at most once."""

    def __init__(self, identity, seconds):
        self.identity = identity
        self.rate = int(identity[1])
        check_rate(self.rate)
        self.target = round(seconds * self.rate)
        self.timing = Timing(self.rate)
        self.position = None  # stream position expected next
        self.elapsed = self.frames = self.missing = self.duplicates = 0
        self.last_packet = None
        self.peaks = [0.0, 0.0]
        self.sums = [0.0, 0.0, 0.0]  # left squared, right squared, left times right
        self.blocks = 0
        self.moment = 0.0
        self.bands = [0.0] * (len(BANDS) - 1)

    def receive(self, values):
        seq, beat, spb, raw, flags, buffer_rate, position, frames, *stats = values
        left, right, ll, rr, lr, blocks, moment, *bands = stats
        if (
            not 0 < frames < POSITION_WRAP
            or not 0 <= position < POSITION_WRAP
            or not (0 <= left <= 100 and 0 <= right <= 100)
            or min(ll, rr, blocks, moment, *bands) < 0
        ):
            raise Invalid("Invalid MCP Tap levels")
        if self.position is not None:
            if values == self.last_packet:
                self.duplicates += 1
                return
            gap = int(position - self.position) % POSITION_WRAP
            if seq <= self.last_packet[0] or gap >= POSITION_WRAP // 2:
                raise Invalid("MCP Tap restarted or packets arrived out of order. Retry")
            if gap:
                self.missing += gap
                self.elapsed += gap
                self.timing.issue("sequence_gap")
        frames = int(frames)
        self.last_packet = values
        self.position = (int(position) + frames) % POSITION_WRAP
        self.elapsed += frames
        self.frames += frames
        self.timing.add(self.elapsed, beat, spb, raw, flags, buffer_rate)
        self.peaks = [max(self.peaks[0], left), max(self.peaks[1], right)]
        self.sums = [a + b for a, b in zip(self.sums, (ll, rr, lr), strict=True)]
        self.blocks += int(blocks)
        self.moment += moment
        self.bands = [a + b for a, b in zip(self.bands, bands, strict=True)]

    def metrics(self):
        ll, rr, lr = self.sums
        power = (ll + rr) / (2 * self.frames)
        peak = max(self.peaks)
        norm = math.sqrt(ll * rr)
        mono = (ll + rr + 2 * lr) / (4 * self.frames) / power if power else 0
        total = sum(self.bands)
        return {
            "sample_peak_dbfs": db(peak**2),
            "rms_dbfs": db(power),
            "crest_db": db(peak**2 / power) if power else None,
            "channel_peak_dbfs": [db(p**2) for p in self.peaks],
            "channel_rms_dbfs": [db(ll / self.frames), db(rr / self.frames)],
            "correlation": round(max(-1.0, min(1.0, lr / norm)), 4) if norm else None,
            # Single-precision sums cannot resolve a mono fold below about -60 dB.
            "mono_change_db": db(mono) if mono > 1e-6 else None,
            "spectral_centroid_hz": round(self.moment / total, 1) if total else None,
            "bands_dbfs": {
                f"{a}-{b}": db(level / self.blocks) if self.blocks else None
                for a, b, level in zip(BANDS, BANDS[1:], self.bands, strict=False)
            },
        }


def metrics_window(sock, seconds):
    """Join a playing tap in Metrics Only mode. No audio crosses the socket."""
    sock.settimeout(0.25)
    started = time.time()
    deadline = time.monotonic() + seconds + 3
    levels = None
    while time.monotonic() < deadline:
        try:
            kind, identity, values = decode(sock.recv(4096))
        except TimeoutError as exc:
            raise Invalid("No active MCP Tap stream") from exc
        if kind == "audio":
            raise Invalid("Turn the tap's Metrics Only switch on for metrics_only")
        if kind == "idle":
            if levels:
                raise Invalid("Tap stopped before the measurement ended")
            raise Invalid("MCP Tap is idle. Start playback before measuring")
        if levels is None:
            levels = Levels(identity, seconds)
        elif identity != levels.identity:
            raise Invalid("Multiple taps or rate changed. Enable exactly one MCP Tap")
        levels.receive(values)
        if levels.elapsed >= levels.target:
            return {
                "mode": "max_metrics",
                "source": {
                    "tap": "MCP Tap, measured in Max, ongoing playback, position not matched",
                    "instance": identity[0],
                    "coverage": {
                        "distinct_frames": levels.frames,
                        "missing_frames": levels.missing,
                        "duplicates": levels.duplicates,
                        "spectral_blocks": levels.blocks,
                        "complete": not levels.missing,
                    },
                    "timing": levels.timing.report(),
                },
                "seconds": round(levels.frames / levels.rate, 4),
                "rate": levels.rate,
                "started_unix": started,
                "metrics": levels.metrics(),
            }
    raise Invalid("MCP Tap timed out")


def _receive(fn, *args):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16 * 1024 * 1024)
        sock.bind(("127.0.0.1", PORT))
        return fn(sock, *args)


def capture_metrics(seconds):
    """Needs neither the audio extra nor a snapshot. Shares the one-measurement lock."""
    from .audio_analysis import _lock

    require_tap()
    if not _lock.acquire(blocking=False):
        raise Invalid("An audio measurement is already in progress")
    try:
        return _receive(metrics_window, seconds)
    except OSError as exc:
        raise Invalid(f"Cannot listen for MCP Tap on local port {PORT}. Is it in use?") from exc
    finally:
        _lock.release()


def capture_playing(seconds, reference):
    from .audio_analysis import analyze

    require_tap()
    return analyze(
        seconds,
        None,
        0,
        reference,
        acquire=lambda: _receive(streaming_window, seconds),
        section=("playing",),
    )


def capture_section(call, start, end, reference):
    from .audio_analysis import analyze

    require_tap()
    if end <= start:
        raise Invalid("end must follow start")
    session = call("session_info")
    if session["is_playing"]:
        raise Invalid("Stop playback before measuring a section")
    duration = (end - start) * 60 / session["tempo"]
    if not 0.5 <= duration <= 29.75:
        raise Invalid("Choose a section from 0.5 to 29.75 seconds")
    key = (session["generation"], start, end, session["tempo"])

    def acquire():
        data, rate, source = _receive(listen, call, session, start, end)
        source.update(start_beat=start, end_beat=end, tempo=session["tempo"])
        return data, rate, source

    return analyze(duration, None, 0, reference, acquire=acquire, section=key)
