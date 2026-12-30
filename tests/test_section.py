"""Exercise the Max observer with synthetic PCM. No DAW, recording or network required."""

import json
import queue
import shutil
import struct
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from abletonlivemcp import max_device, section
from abletonlivemcp.errors import Invalid
from abletonlivemcp.permissions import required_permissions

RATE = 48000
SPB = RATE / 2
ID = (100, RATE)


def packet(address, *values):
    def string(value):
        return value + b"\0" * (4 - len(value) % 4)

    types = "".join("i" if isinstance(v, int) else "f" for v in values)
    return (
        string(address.encode())
        + string(("," + types).encode())
        + struct.pack(">" + types, *values)
    )


def audio(seq, start=0, frames=240, amplitude=0.5):
    samples = np.sin((np.arange(frames) + seq * frames) * 2 * np.pi * 100 / RATE) * amplitude
    return packet("/almcp/audio", *ID, seq, start + seq * frames / SPB, SPB, *np.repeat(samples, 2))


def ready():
    return {
        "state": "ready",
        "operation": "token",
        "result": {
            "measurement": {"first_beat": 0},
            "status": "complete",
            "restored": {"transport": "restored"},
        },
    }


def test_device_layout_and_preserve_edits(tmp_path):
    result = max_device.build(tmp_path)
    raw = result.read_bytes()
    assert raw[:4] == b"ampf" and raw[8:12] == b"aaaa"
    assert struct.unpack("<I", raw[28:32])[0] == len(raw) - 32
    root = json.loads(raw[32:-1])["patcher"]
    boxes = {row["box"]["id"]: row["box"] for row in root["boxes"]}
    assert boxes["switch"]["maxclass"] == "live.toggle"
    assert boxes["switch"]["parameter_enable"] == 1
    assert all("---tap" in boxes[key]["text"] for key in ("ring", "write", "send"))
    links = [x["patchline"] for x in root["lines"]]
    for i in (0, 1):
        assert {"source": ["in", i], "destination": ["out", i]} in links
    assert {"source": ["clock", 6], "destination": ["pack", 2]} in links
    assert not any(
        link["source"][0] == "switch" and link["destination"][0] == "out" for link in links
    )
    assert max_device.build(tmp_path) == result
    result.write_bytes(b"personal edit")
    with pytest.raises(FileExistsError):
        max_device.build(tmp_path)
    assert result.read_bytes() == b"personal edit"


def test_crop_and_reject_faulty_measurements():
    w = section.Window(ID, 0.1, 1.1, 120)
    for seq in range(111):
        w.receive(audio(seq))
    data, rate, source = w.finish(ready())
    assert rate == RATE and data.shape == (24000, 2) and source["operation"] == "token"
    assert data[120, 0] == pytest.approx(0.5)
    with pytest.raises(Invalid, match="rejected"):
        w.finish({"state": "failed"})


@pytest.mark.parametrize(
    "bad",
    [
        b"garbage",
        packet("/almcp/error", 100),
        audio(2),
        audio(1, 0.15),
        packet("/almcp/idle", *ID),
        packet("/almcp/idle", 1, RATE),
        packet("/almcp/audio", *ID, 1, 0.01, SPB, np.nan, 0),
        packet("/almcp/audio", *ID, 1, 0.01, SPB + 10, 0, 0),
    ],
)
def test_dropped_invalid_or_drifting_streams(bad):
    w = section.Window(ID, 0, 1, 120)
    w.receive(audio(0))
    with pytest.raises(Invalid):
        w.receive(bad)
    with pytest.raises(Invalid, match="Incomplete"):
        w.finish(ready())


def test_reference_checks_precede_playback(monkeypatch):
    calls = []

    def bridge(method):
        calls.append(method)
        return {"generation": 4, "tempo": 120, "is_playing": False}

    monkeypatch.delenv("ABLETONLIVEMCP_MAX_TAP", raising=False)
    with pytest.raises(Invalid, match="MAX_TAP"):
        section.capture_section(bridge, 1, 2, None)
    assert not calls
    monkeypatch.setenv("ABLETONLIVEMCP_MAX_TAP", "1")

    def listen(sock, call, session, start, end):
        calls.append("capture")
        w = section.Window(ID, start, end, 120)
        for i in range(100):
            w.receive(audio(i, start, amplitude=0.5 if calls.count("capture") == 1 else 0.25))
        return w.finish(ready())

    monkeypatch.setattr(section, "listen", listen)

    class Fake:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def bind(self, addr):
            assert addr == ("127.0.0.1", max_device.PORT)

        def setsockopt(self, *args):
            pass

    monkeypatch.setattr(
        section,
        "socket",
        SimpleNamespace(
            socket=lambda *_: Fake(), AF_INET=2, SOCK_DGRAM=2, SOL_SOCKET=1, SO_RCVBUF=1
        ),
    )
    ref = section.capture_section(bridge, 1, 2, None)["snapshot"]
    with pytest.raises(Invalid, match="same Set"):
        section.capture_section(bridge, 3, 4, ref)
    assert calls.count("capture") == 1
    b = section.capture_section(bridge, 1, 2, ref)
    assert b["comparison"]["match_gain_db"] == pytest.approx(6.02, abs=0.01)
    assert b["source"]["start_beat"] == 1
    json.dumps(b, allow_nan=False)


def test_join_playing_tap_and_reject_idle():
    stream = iter(audio(i) for i in range(50, 150))
    sock = SimpleNamespace(settimeout=lambda _: None, recv=lambda _: next(stream))
    data, rate, source = section.streaming_window(sock, 0.5)
    assert rate == RATE and len(data) == 24000 and source["first_packet_beat"] == 0.5
    sock.recv = lambda _: packet("/almcp/idle", *ID)
    with pytest.raises(Invalid, match="idle"):
        section.streaming_window(sock, 0.5)


class FakeTap:
    """Heartbeats until playback, then a bounded queue standing in for the socket buffer."""

    def __init__(self, packets, size=0, delay=0.0):
        self.packets, self.delay = packets, delay
        self.queue = queue.Queue(size)
        self.started = []

    def settimeout(self, _):
        pass

    def recv(self, _):
        if not self.started:
            time.sleep(0.002)
            return packet("/almcp/idle", *ID)
        time.sleep(self.delay)
        try:
            return self.queue.get(timeout=0.05)
        except queue.Empty:
            raise TimeoutError from None

    def bridge(self, method, args):
        if method == "meter_range":
            self.started.append(args)
            return {"operation": {"operation": "token"}}
        assert method == "operation" and args == {"operation": "token"}
        # A bridge call blocks its caller while the tap keeps sending.
        for item in self.packets:
            self.queue.put(item, timeout=2)
        self.packets = []
        return ready()

    def listen(self, start=1, end=2):
        return section.listen(self, self.bridge, {"generation": 1, "tempo": 120}, start, end)


def test_section_drives_meter_and_observes_restoration():
    tap = FakeTap([audio(i, 0.8) for i in range(141)])
    data, rate, source = tap.listen()
    assert len(data) == rate // 2 and source["restored"]["transport"] == "restored"
    assert tap.started[0]["start"] == 0.8 and tap.started[0]["end"] == 2.2


def test_socket_is_drained_while_the_bridge_blocks():
    tap = FakeTap([audio(i, 0.8) for i in range(141)], size=16)
    assert len(tap.listen()[0]) == RATE // 2


def test_final_drain_lasts_as_long_as_packets_arrive(monkeypatch):
    rate, spb = 192000, 96000
    monkeypatch.setitem(globals(), "ID", (100, rate))
    packets = [
        packet("/almcp/audio", *ID, i, 0.8 + i * 256 / spb, spb, *[0.25] * 512) for i in range(525)
    ]
    data, measured, _ = FakeTap(packets, delay=0.003).listen()
    assert measured == rate and data.shape == (rate // 2, 2) and (data == 0.25).all()


def test_bridge_error_is_not_hidden_by_the_receiver():
    tap = FakeTap([])

    def bridge(method, args):
        if method == "operation":
            raise ConnectionError("bridge closed")
        return tap.bridge(method, args)

    with pytest.raises(ConnectionError, match="bridge closed"):
        section.listen(tap, bridge, {"generation": 1, "tempo": 120}, 1, 2)


@pytest.mark.parametrize(
    "late",
    [
        b"garbage",
        packet("/almcp/error", 100),
        audio(500),
        packet("/almcp/idle", 1, RATE),
        packet("/almcp/audio", 1, RATE, 0, 9.0, SPB + 10, 0, 0),
    ],
)
def test_late_packets_cannot_invalidate_a_full_capture(late):
    w = section.Window(ID, 1, 2, 120)
    for seq in range(141):
        w.receive(audio(seq, 0.8))
    before = w.data.copy()
    w.receive(late)
    data, _, source = w.finish(ready())
    assert (data == before).all() and source["instance"] == ID[0]


def test_beat_zero_crops_real_audio_from_before_the_transport_start():
    w = section.Window(ID, 0, 1, 120)
    for seq in range(340):  # 1.2 s observed before beat 0
        w.receive(audio(seq, -2.4))
    data, _, source = w.finish(ready())
    want = np.sin((np.arange(24000) + 57600) * 2 * np.pi * 100 / RATE) * 0.5
    assert data[:, 0] == pytest.approx(want, abs=1e-5)
    assert source["first_packet_beat"] == pytest.approx(-2.4)


def test_missing_start_is_reported_and_never_filled():
    w = section.Window(ID, 0, 1, 120)
    with pytest.raises(Invalid, match=r"first 10\.0 ms.*missing.*Beat 0"):
        w.receive(audio(0, 0.02))
    assert w.count == 0
    with pytest.raises(Invalid, match=r"missing.*earlier"):
        section.Window(ID, 4, 5, 120).receive(audio(0, 4.02))


HARNESS = """
const fs = require("fs"), vm = require("vm");
const {rate, ticks} = JSON.parse(fs.readFileSync(0, "utf8"));
const frames = rate * 2, out = [];
let now = 0, cursor = 0;
function Buffer() {}
Buffer.prototype.framecount = () => frames;
Buffer.prototype.length = () => 2000;
Buffer.prototype.peek = (ch, at, n) => {
    // Each sample holds its absolute position in the recorded stream.
    const v = [];
    for (let i = 0; i < n; ++i) v.push(cursor - ((cursor - at - i) % frames + frames) % frames);
    return n === 1 ? v[0] : v;
};
function FakeDate() {}
FakeDate.prototype.getTime = () => now;
const box = {Buffer, Date: FakeDate, Math, jsarguments: ["", "x"], outlet: (_, m) => out.push(m)};
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), box);
for (const [ms, playing, beat] of ticks) {
    now = ms + 1e6;
    cursor = Math.round(ms * rate / 1000);
    box.list(cursor % frames / frames, playing, beat, rate / 2, 26);
}
console.log(JSON.stringify(out.filter(m => m[0] !== "/almcp/idle")));
"""


def run_tap(rate, ticks):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js runs the Max script offline")
    script = Path(section.__file__).with_name("tap.js")
    done = subprocess.run(
        [node, "-e", HARNESS, str(script)],
        input=json.dumps({"rate": rate, "ticks": ticks}),
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    messages = json.loads(done.stdout)
    assert messages and [m[3] for m in messages] == list(range(len(messages)))
    left = [v for m in messages for v in m[6::2]]
    assert left == list(range(int(left[0]), int(left[0]) + len(left)))
    return messages, left


def test_tap_sends_recorded_audio_from_before_the_start():
    idle = [[ms, 0, 0] for ms in range(0, 2100, 20)]  # crosses the ring's wrap
    messages, left = run_tap(RATE, [*idle, [2100, 1, 0.01], [2120, 1, 0.05]])
    assert left[0] == (2080 - 100) * 48
    assert messages[0][4] == pytest.approx(0.01 - 0.24)


def test_tap_sends_only_audio_it_observed():
    messages, left = run_tap(RATE, [[500, 0, 0], [520, 1, 0.01]])
    assert left[0] == 500 * 48 and messages[0][4] == pytest.approx(0.01 - 0.04)


def test_tap_survives_a_stalled_start_at_192_khz_within_max_limits():
    idle = [[ms, 0, 0] for ms in range(0, 200, 20)]
    messages, left = run_tap(192000, [*idle, [1580, 1, 0.02]])
    assert left[0] == 80 * 192 and left[-1] == 1580 * 192 - 1
    # The receiver reads 4096 bytes. Max's udpsend allows 5096 per packet by default.
    assert max(len(packet(m[0], *map(float, m[1:]))) for m in messages) <= 4096
    # One catch-up must fit the send queue, which holds only 512 messages by default.
    root = max_device.patcher()["patcher"]
    boxes = {row["box"]["id"]: row["box"] for row in root["boxes"]}
    assert len(messages) <= int(boxes["queue"]["text"].removeprefix("maxqueuesize "))
    links = [row["patchline"] for row in root["lines"]]
    assert {"source": ["queue", 0], "destination": ["udp", 0]} in links


def test_control_permissions():
    assert required_permissions("live_analyze_section") == {"transport"}
    assert required_permissions("live_create_group") == {"edit"}
    assert required_permissions("live_write_vital_preset") == {"files"}
