"""Receive the opt-in MCP Tap over loopback during one verified meter operation."""

import math
import os
import socket
import struct
import threading
import time

from .audio_analysis import check_rate
from .errors import Invalid
from .max_device import PORT

MAX_PREROLL = 2.0  # seconds, the length of the tap's ring buffer
QUIET = 0.3  # seconds without new audio before a capture counts as over


def decode(packet):
    """Only the three flat OSC messages emitted by tap.js. Max may encode ints as floats."""
    try:
        split = packet.index(b"\0")
        address = packet[:split]
        start = (split + 4) & ~3
        end = packet.index(b"\0", start)
        types = packet[start:end]
        if not types.startswith(b",") or set(types[1:]) - set(b"if"):
            raise ValueError
        values = struct.unpack(">" + types[1:].decode("ascii"), packet[(end + 4) & ~3 :])
        n = len(values)
        if not all(map(math.isfinite, values)):
            raise ValueError
        if address == b"/almcp/idle" and n == 2:
            return values, None
        if address == b"/almcp/audio" and 7 <= n <= 517 and n % 2:
            return values[:2], values[2:]
    except (ValueError, struct.error):
        pass
    raise Invalid("Invalid MCP Tap packet or missing host timing")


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

    def receive(self, packet):
        import numpy as np

        if self.count == len(self.data):
            return  # nothing sent after the section can change it
        identity, chunk = decode(packet)
        if identity != self.identity:
            raise Invalid("Multiple taps or rate changed. Enable exactly one MCP Tap")
        if chunk is None:
            if self.sequence:
                raise Invalid("Tap stopped before the section ended")
            return
        seq, beat, spb, *audio = chunk
        if seq != self.sequence or abs(spb - self.spb) > self.spb * 0.0001:
            raise Invalid("Tap packet gap, reordered samples or tempo change")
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
            raise Invalid("Tap clock drift exceeded 35 ms")
        self.drift = max(self.drift, drift)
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
        """Wait for queued audio for as long as it keeps arriving. Each packet advances the
        window, so this ends."""
        seen, quiet = self.window.sequence, time.monotonic() + QUIET
        while self.is_alive() and self.window.count < len(self.window.data):
            if self.window.sequence != seen:
                seen, quiet = self.window.sequence, time.monotonic() + QUIET
            elif time.monotonic() >= quiet:
                return
            time.sleep(0.005)


def listen(sock, call, session, start, end):
    deadline = time.monotonic() + 1.5
    sock.settimeout(0.05)
    identity = None
    while time.monotonic() < deadline:
        try:
            source, chunk = decode(sock.recv(4096))
        except TimeoutError:
            continue
        if chunk is not None or (identity and source != identity):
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
            identity, chunk = decode(packet)
            if not chunk:
                raise Invalid("MCP Tap is idle. Start playback or use live_analyze_section")
            seq, beat, spb = chunk[:3]
            rate = identity[1]
            if not (32000 <= rate <= 192000 and rate * 0.05 <= spb <= rate * 6):
                raise Invalid("Invalid sample rate or tempo")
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
                },
            )
    raise Invalid("MCP Tap timed out")


def _receive(fn, *args):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16 * 1024 * 1024)
        sock.bind(("127.0.0.1", PORT))
        return fn(sock, *args)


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
