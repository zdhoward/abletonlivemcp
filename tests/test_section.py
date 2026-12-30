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
    return pcm(seq, start + seq * frames / SPB, SPB, *np.repeat(samples, 2))


def pcm(seq, beat, spb, *samples, identity=None, raw=120.0, flags=26):
    identity = identity or ID
    return packet("/almcp/2/audio", *identity, seq, beat, spb, raw, flags, identity[1], *samples)


def idle(identity=None, metrics=0):
    return packet("/almcp/2/idle", *(identity or ID), metrics)


def levels(seq, position=None, frames=960, *, beat=None, raw=120.0, flags=26, amplitude=0.5):
    position = seq * frames if position is None else position
    beat = (position + frames) / SPB if beat is None else beat
    power = frames * amplitude**2
    header = (seq, beat, SPB, raw, flags, RATE, position % 2**23, frames)
    stats = (amplitude, amplitude, power, power, power)
    return packet("/almcp/2/levels", *ID, *header, *stats, 1, 100.0, 1.0, *[0.0] * 6)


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
        packet("/almcp/2/error", *ID, 0.0, 1.5, 8),
        audio(2),
        audio(1, 0.15),
        idle(),
        idle((1, RATE)),
        pcm(1, 0.01, SPB, np.nan, 0),
        pcm(1, 0.01, SPB + 10, 0, 0),
        levels(1),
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
    sock.recv = lambda _: idle()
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
            return idle()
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
        pcm(i, 0.8 + i * 256 / spb, spb, *[0.25] * 512, identity=(100, rate)) for i in range(525)
    ]
    data, measured, _ = FakeTap(packets, delay=0.003).listen()
    assert measured == rate and data.shape == (rate // 2, 2) and (data == 0.25).all()


def test_final_drain_has_an_absolute_limit(monkeypatch):
    monkeypatch.setattr(section, "DRAIN", 0.3, raising=False)
    # Always arriving within the quiet timeout, but far too slowly to be a real backlog.
    tap = FakeTap([audio(i, 0.8) for i in range(141)], delay=0.05)
    began = time.monotonic()
    with pytest.raises(Invalid, match=r"drain.*operation token"):
        tap.listen()
    assert time.monotonic() - began < 2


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
        packet("/almcp/2/error", *ID, 0.0, 1.5, 8),
        audio(500),
        idle((1, RATE)),
        pcm(0, 9.0, SPB + 10, 0, 0, identity=(1, RATE)),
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
const {rate, ticks, tempo, flags, metrics, buffer, tone} = JSON.parse(fs.readFileSync(0, "utf8"));
// The buffer keeps the frame count of the rate it was created at.
const frames = buffer * 2, out = [];
let now = 0, cursor = 0;
function Buffer() {}
Buffer.prototype.framecount = () => frames;
Buffer.prototype.length = () => 2000;
Buffer.prototype.peek = (ch, at, n) => {
    // Each sample holds its absolute position in the recorded stream.
    const v = [];
    for (let i = 0; i < n; ++i) {
        const k = cursor - ((cursor - at - i) % frames + frames) % frames;
        v.push(tone ? tone[ch - 1] * Math.sin(2 * Math.PI * tone[2] * k / rate) : k);
    }
    return n === 1 ? v[0] : v;
};
function FakeDate() {}
FakeDate.prototype.getTime = () => now;
const box = {Buffer, Date: FakeDate, Math, jsarguments: ["", "x"], outlet: (_, m) => out.push(m)};
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), box);
if (metrics) box.metrics_only(1);
for (const [ms, playing, beat] of ticks) {
    now = ms + 1e6;
    cursor = Math.round(ms * rate / 1000);
    box.list(cursor % frames / frames, playing, beat, tempo, flags, rate);
}
console.log(JSON.stringify(out.filter(m => !m[0].endsWith("/idle"))));
"""


def run_script(rate, ticks, *, tempo=None, flags=26, metrics=False, buffer=None, tone=None):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js runs the Max script offline")
    script = Path(section.__file__).with_name("tap.js")
    done = subprocess.run(
        [node, "-e", HARNESS, str(script)],
        input=json.dumps(
            {
                "rate": rate,
                "ticks": ticks,
                "tempo": tempo or rate / 2,
                "flags": flags,
                "metrics": metrics,
                "buffer": buffer or rate,
                "tone": tone,
            }
        ),
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    return json.loads(done.stdout)


def run_tap(rate, ticks, **options):
    messages = run_script(rate, ticks, **options)
    assert messages and [m[3] for m in messages] == list(range(len(messages)))
    left = [v for m in messages for v in m[9::2]]
    assert left == list(range(int(left[0]), int(left[0]) + len(left)))
    return messages, left


def test_tap_sends_recorded_audio_from_before_the_start():
    stopped = [[ms, 0, 0] for ms in range(0, 2100, 20)]  # crosses the ring's wrap
    messages, left = run_tap(RATE, [*stopped, [2100, 1, 0.01], [2120, 1, 0.05]])
    assert left[0] == (2080 - 100) * 48
    assert messages[0][4] == pytest.approx(0.01 - 0.24)


def test_tap_sends_only_audio_it_observed():
    messages, left = run_tap(RATE, [[500, 0, 0], [520, 1, 0.01]])
    assert left[0] == 500 * 48 and messages[0][4] == pytest.approx(0.01 - 0.04)


@pytest.mark.parametrize("rate,buffer", [(176400, 44100), (192000, 48000), (192000, 44100)])
def test_tap_high_dsp_rate_with_shorter_ring(rate, buffer):
    ticks = [[ms, 1, ms / 500] for ms in range(440, 541, 20)]
    _, left = run_tap(rate, ticks, buffer=buffer)
    assert len(left) == rate // 10
    levels = run_script(rate, ticks, buffer=buffer, metrics=True)
    assert len(levels) == 5 and all(m[0] == "/almcp/2/levels" for m in levels)


def test_tap_survives_a_stalled_start_at_192_khz_within_max_limits():
    stopped = [[ms, 0, 0] for ms in range(0, 200, 20)]
    messages, left = run_tap(192000, [*stopped, [1580, 1, 0.02]])
    assert left[0] == 80 * 192 and left[-1] == 1580 * 192 - 1
    # The receiver reads 4096 bytes. Max's udpsend allows 5096 per packet by default.
    assert max(len(packet(m[0], *map(float, m[1:]))) for m in messages) <= 4096
    # One catch-up must fit the send queue, which holds only 512 messages by default.
    root = max_device.patcher()["patcher"]
    boxes = {row["box"]["id"]: row["box"] for row in root["boxes"]}
    assert len(messages) <= int(boxes["queue"]["text"].removeprefix("maxqueuesize "))
    links = [row["patchline"] for row in root["lines"]]
    assert {"source": ["queue", 0], "destination": ["udp", 0]} in links


def playing_ticks(start_ms, count, beat, bpm):
    return [[start_ms + 20 * i, 1, beat + i * 0.02 * bpm / 60] for i in range(count)]


def encode(message):
    return packet(message[0], *message[1:])


def test_bpm_tempo_is_normalized_before_packet_beats():
    """Live 12.4.17 at 136 BPM: plugsync~ reported 136.0, documented as samples per beat."""
    ticks = playing_ticks(500, 60, 32.009033203125, 136)
    messages, _ = run_tap(RATE, ticks, tempo=136.0)
    spb = RATE * 60 / 136
    # The second tick is the first one sent. Its 960 frames start at the first tick's beat.
    assert messages[0][4] == pytest.approx(32.009033203125, abs=1e-6)
    assert messages[1][4] == pytest.approx(32.009033203125 + 256 / spb, abs=1e-6)
    assert messages[0][5] == pytest.approx(spb) and messages[0][6] == 136
    stream = iter([encode(m) for m in messages])
    sock = SimpleNamespace(settimeout=lambda _: None, recv=lambda _: next(stream))
    data, _, source = section.streaming_window(sock, 1)
    timing = source["timing"]
    assert len(data) == RATE and timing["tempo_unit"] == "bpm" and not timing["issues"]
    assert timing["measured_bpm"] == pytest.approx(136, abs=0.1)
    w = section.Window(tuple(messages[0][1:3]), 32.1, 33.1, 136)
    for m in messages:
        w.receive(encode(m))
    assert w.finish(ready())[2]["timing"]["tempo_unit"] == "bpm"


def test_samples_per_beat_tempo_is_left_alone():
    messages, _ = run_tap(RATE, playing_ticks(500, 3, 4, 136), tempo=RATE * 60 / 136)
    assert messages[0][5] == messages[0][6] == pytest.approx(RATE * 60 / 136)


@pytest.mark.parametrize("options", [{"tempo": 5.0}, {"flags": 8}])
def test_unusable_host_timing_is_reported_with_its_values(options):
    messages = run_script(RATE, playing_ticks(500, 2, 4, 120), **options)
    assert messages[0][0] == "/almcp/2/error"
    with pytest.raises(Invalid, match=r"tempo field .*PPQ 4\.04.*flags"):
        section.decode(encode(messages[0]))


def test_dsp_rate_wins_over_a_buffer_made_at_another_rate():
    messages, left = run_tap(96000, playing_ticks(100, 4, 0, 120), buffer=44100)
    assert messages[0][2] == 96000 and messages[0][8] == 44100
    assert len(left) == 3 * 1920
    # This buffer holds 919 ms at 96 kHz, so a 1 s stall has overwritten unread audio.
    messages, left = run_tap(96000, [[100, 1, 0], [1100, 1, 2], [1120, 1, 2.04]], buffer=44100)
    assert len(left) == 1920


def test_old_tap_must_be_rebuilt():
    with pytest.raises(Invalid, match="rebuild"):
        section.decode(packet("/almcp/audio", *ID, 0, 32.0, 136.0, 0, 0))


def test_wrong_mode_and_gap_messages_name_the_problem():
    w = section.Window(ID, 0, 1, 120)
    with pytest.raises(Invalid, match="Metrics Only"):
        w.receive(levels(0))
    w.receive(audio(0))
    with pytest.raises(Invalid, match="expected packet 1, received 3"):
        w.receive(audio(3))
    w = section.Window(ID, 0, 1, 120)
    with pytest.raises(Invalid, match="120.*130"):
        w.receive(pcm(0, 0, RATE * 60 / 130, 0, 0, raw=130.0))
    with pytest.raises(Invalid, match="Metrics Only"):
        section.listen(
            SimpleNamespace(settimeout=lambda _: None, recv=lambda _: idle(metrics=1)),
            None,
            {"tempo": 120},
            0,
            1,
        )


def collect(packets, seconds=0.5):
    stream = iter(packets)
    sock = SimpleNamespace(settimeout=lambda _: None, recv=lambda _: next(stream))
    return section.metrics_window(sock, seconds)


def test_max_metrics_match_the_host_analysis():
    from abletonlivemcp.audio_analysis import metrics

    messages = run_script(
        RATE, playing_ticks(1000, 120, 8, 136), tempo=136.0, metrics=True, tone=[0.5, -0.25, 1000]
    )
    assert {m[0] for m in messages} == {"/almcp/2/levels"}
    reply = collect([encode(m) for m in messages], 2)
    got = reply["metrics"]
    t = np.arange(2 * RATE) / RATE
    wave = np.sin(2 * np.pi * 1000 * t)
    want = metrics(np.stack((0.5 * wave, -0.25 * wave), axis=1), RATE)
    for key in ("sample_peak_dbfs", "rms_dbfs", "crest_db", "correlation", "mono_change_db"):
        assert got[key] == pytest.approx(want[key], abs=0.02), key
    assert got["bands_dbfs"].keys() == want["bands_dbfs"].keys()
    assert got["bands_dbfs"]["500-2000"] == pytest.approx(want["bands_dbfs"]["500-2000"], abs=0.05)
    assert got["bands_dbfs"]["60-120"] is None or got["bands_dbfs"]["60-120"] < -80
    assert got["spectral_centroid_hz"] == pytest.approx(1000, abs=2)
    coverage = reply["source"]["coverage"]
    assert coverage["distinct_frames"] == 2 * RATE and coverage["complete"]
    assert not reply["source"]["timing"]["issues"]
    json.dumps(reply, allow_nan=False)


def test_max_metrics_count_distinct_frames_and_report_gaps():
    packets = [levels(i) for i in range(30)]
    packets[5:5] = [levels(4), levels(4)]  # repeated readings are not more audio
    clean = collect(packets)["source"]
    assert clean["coverage"]["distinct_frames"] == 24000 and clean["coverage"]["duplicates"] == 2
    packets = [levels(i) for i in range(30) if i not in (7, 8)]
    source = collect(packets)["source"]
    assert source["coverage"]["missing_frames"] == 1920 and not source["coverage"]["complete"]
    assert source["coverage"]["distinct_frames"] == 24000 - 1920
    assert "sequence_gap" in source["timing"]["issues"]
    wrap = 2**23 - 9600
    assert collect([levels(i, wrap + i * 960) for i in range(30)])["source"]["coverage"]["complete"]


def test_metrics_reject_restart_even_if_first_packet_is_lost():
    packets = [levels(i) for i in range(10)] + [levels(i) for i in range(1, 35)]
    with pytest.raises(Invalid, match="restarted"):
        collect(packets)


def test_metrics_reject_rewound_frames_even_with_increasing_sequence():
    packets = [levels(0, frames=4800)] + [levels(i) for i in range(1, 35)]
    with pytest.raises(Invalid, match="restarted"):
        collect(packets)


def test_metrics_measure_tempo_across_loop_boundaries():
    packets = [levels(i, beat=(3.5 + i * 0.04) % 4) for i in range(210)]
    timing = collect(packets, 4.0)["source"]["timing"]
    assert timing["measured_bpm"] == pytest.approx(120, abs=0.01)
    assert timing["issues"] == ["ppq_loop_or_jump"]


def test_one_metrics_packet_cannot_measure_ppq_progress():
    timing = collect([levels(0, frames=24000)])["source"]["timing"]
    assert timing["measured_bpm"] is None and not timing["issues"]


def test_max_metrics_survive_bad_timing_but_say_so():
    source = collect([levels(i, beat=3.0, raw=5.0, flags=8) for i in range(30)])["source"]
    assert set(source["timing"]["issues"]) == {
        "host_flags_incomplete",
        "tempo_unusable",
        "ppq_not_advancing",
    }


@pytest.mark.parametrize(
    ("packets", "match"),
    [
        ([idle(metrics=1)], "idle"),
        ([audio(0)], "Metrics Only"),
        ([levels(3), levels(4), levels(0)], "restarted"),
        ([levels(0), idle(metrics=1)], "stopped"),
        ([levels(0, amplitude=1000)], "levels"),
    ],
)
def test_max_metrics_reject_streams_they_cannot_measure(packets, match):
    with pytest.raises(Invalid, match=match):
        collect(packets)


def test_silent_max_metrics_are_null():
    result = collect([levels(i, amplitude=0.0) for i in range(30)])["metrics"]
    assert result["rms_dbfs"] is None and result["correlation"] is None


def test_metrics_only_tool_contract(monkeypatch):
    from abletonlivemcp.errors import Invalid as Refused
    from abletonlivemcp.tools import monitoring

    for kwargs in ({}, {"max_tap": True, "reference": "a" * 32}):
        with pytest.raises((Refused, Exception), match="metrics_only"):
            monitoring.live_analyze_audio(1, metrics_only=True, **kwargs)
    monkeypatch.setattr(monitoring, "capture_metrics", lambda seconds: {"seconds": seconds})
    reply = monitoring.live_analyze_audio(1, max_tap=True, metrics_only=True)
    assert reply["data"] == {"seconds": 1}


def test_device_has_an_explicit_metrics_switch_and_dsp_rate():
    root = max_device.patcher()["patcher"]
    boxes = {row["box"]["id"]: row["box"] for row in root["boxes"]}
    saved = boxes["metrics"]["saved_attribute_attributes"]["valueof"]
    assert saved["parameter_longname"] == "Metrics Only" and saved["parameter_initial"] == [0]
    links = [row["patchline"] for row in root["lines"]]
    for src, outlet, dest, inlet in (
        ("metrics", 0, "mode", 0),
        ("mode", 0, "send", 0),
        ("tick", 1, "dsp", 0),
        ("dsp", 1, "pack", 5),
    ):
        assert {"source": [src, outlet], "destination": [dest, inlet]} in links


def test_control_permissions():
    assert required_permissions("live_analyze_section") == {"transport"}
    assert required_permissions("live_create_group") == {"edit"}
    assert required_permissions("live_write_vital_preset") == {"files"}
