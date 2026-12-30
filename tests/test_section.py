"""Exercise the Max observer with synthetic PCM. No DAW, recording or network required."""

import json
import struct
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


@pytest.mark.parametrize("slow_bridge", [False, True])
def test_section_drives_meter_and_observes_restoration(monkeypatch, slow_bridge):
    now = [0.0]
    monkeypatch.setattr(section, "time", SimpleNamespace(monotonic=lambda: now[0]))
    started = []
    chunks = iter(audio(i, 0.8) for i in range(121))

    def recv(_):
        now[0] += 0.005
        if not started or now[0] > 0.76:
            return packet("/almcp/idle", *ID)
        return next(chunks, packet("/almcp/idle", *ID))

    def bridge(method, args):
        if method == "meter_range":
            started.append(args)
            return {"operation": {"operation": "token"}}
        assert method == "operation" and args == {"operation": "token"}
        return ready() if slow_bridge or now[0] > 0.77 else {"state": "pending"}

    sock = SimpleNamespace(settimeout=lambda _: None, recv=recv)
    data, rate, source = section.listen(sock, bridge, {"generation": 1, "tempo": 120}, 1, 2)
    assert len(data) == rate // 2 and source["restored"]["transport"] == "restored"
    assert started[0]["start"] == 0.8 and started[0]["end"] == 2.2


def test_control_permissions():
    assert required_permissions("live_analyze_section") == {"transport"}
    assert required_permissions("live_create_group") == {"edit"}
    assert required_permissions("live_write_vital_preset") == {"files"}
