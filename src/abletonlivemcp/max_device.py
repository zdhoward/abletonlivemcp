"""Build a Max for Live audio effect and sibling js from this package, without starting Max."""

import argparse
import json
import struct
from pathlib import Path

PORT = 17943


def patcher():
    boxes, lines = [], []

    def box(key, text, x, y, width, kind="newobj", visible=False):
        rect = [x, y, width, 24]
        obj = {"id": key, "maxclass": kind, "patching_rect": rect}
        if text:
            obj["text"] = text
        if visible:
            obj.update(presentation=1, presentation_rect=rect)
        boxes.append({"box": obj})

    def connect(src, outlet, dest, inlet):
        lines.append({"patchline": {"source": [src, outlet], "destination": [dest, inlet]}})

    def toggle(key, name, x, y):
        """An automatable Live parameter that is off whenever the device loads."""
        box(key, "", x, y, 24, "live.toggle", True)
        boxes[-1]["box"].update(
            parameter_enable=1,
            varname=name,
            numinlets=1,
            numoutlets=1,
            saved_attribute_attributes={
                "valueof": {
                    "parameter_longname": name,
                    "parameter_shortname": name,
                    "parameter_enum": ["Off", "On"],
                    "parameter_type": 2,
                    "parameter_mmax": 1,
                    "parameter_initial_enable": 1,
                    "parameter_initial": [0],
                    "parameter_modmode": 0,
                }
            },
        )

    toggle("switch", "Stream", 8, 10)
    toggle("metrics", "Metrics Only", 8, 68)
    box("title", "MCP Tap  |  Enable local stereo stream", 40, 10, 285, "comment", True)
    box("hint", "Enable ONE tap. Disable after measuring.", 8, 42, 300, "comment", True)
    box("about", "Metrics Only  |  Send levels, no audio", 40, 68, 285, "comment", True)
    box("in", "plugin~", 8, 98, 80)
    box("out", "plugout~", 8, 390, 80)
    box("ring", "buffer~ ---tap 2000 2", 110, 98, 165)
    box("write", "record~ ---tap 2 @loop 1", 110, 154, 180)
    box("timer", "qmetro 20", 332, 98, 100)
    box("tick", "t b b", 332, 142, 70)
    box("clock", "plugsync~", 332, 193, 190)
    box("dsp", "dspstate~", 455, 154, 80)
    box("mode", "prepend metrics_only", 332, 260, 140)
    box("cursor", "snapshot~", 110, 211, 100)
    box("pack", "pack 0. 0 0. 0. 0 0.", 110, 260, 200)
    box("send", "js MCP-Tap.js ---tap", 110, 311, 175)
    box("udp", f"udpsend 127.0.0.1 {PORT}", 110, 374, 210)
    box("reset", "reset", 455, 99, 56, "message")
    # One catch-up after a stall at 192 kHz exceeds udpsend's default of 512 messages.
    box("queue", "maxqueuesize 4096", 455, 311, 130, "message")
    for i in (0, 1):
        connect("in", i, "out", i)
        connect("in", i, "write", i)
    for key in ("queue", "reset", "write", "timer"):
        connect("switch", 0, key, 0)
    connect("queue", 0, "udp", 0)
    connect("reset", 0, "send", 0)
    connect("timer", 0, "tick", 0)
    connect("tick", 1, "clock", 0)
    connect("tick", 1, "dsp", 0)
    connect("dsp", 1, "pack", 5)
    connect("metrics", 0, "mode", 0)
    connect("mode", 0, "send", 0)
    connect("tick", 0, "cursor", 0)
    connect("write", 0, "cursor", 0)
    connect("cursor", 0, "pack", 0)
    for i, j in ((0, 1), (6, 2), (5, 3), (8, 4)):
        connect("clock", i, "pack", j)
    connect("pack", 0, "send", 0)
    connect("send", 0, "udp", 0)
    return {
        "patcher": {
            "fileversion": 1,
            "appversion": {
                "major": 8,
                "minor": 6,
                "revision": 0,
                "architecture": "x64",
                "modernui": 1,
            },
            "classnamespace": "box",
            "rect": [0, 0, 600, 450],
            "openinpresentation": 1,
            "devicewidth": 325,
            "parameters": {
                "switch": ["Stream", "Stream", 0],
                "metrics": ["Metrics Only", "Metrics Only", 0],
            },
            "boxes": boxes,
            "lines": lines,
        }
    }


def build(folder):
    payload = json.dumps(patcher(), indent=2).encode() + b"\n\0"
    data = (
        struct.pack("<4sI4s4sII4sI", b"ampf", 4, b"aaaa", b"meta", 4, 0, b"ptch", len(payload))
        + payload
    )
    folder.mkdir(parents=True, exist_ok=True)
    files = {"MCP-Tap.js": Path(__file__).with_name("tap.js").read_bytes(), "MCP Tap.amxd": data}
    for name, contents in files.items():
        dest = folder / name
        if dest.exists() and dest.read_bytes() != contents:
            raise FileExistsError(f"Preserving {dest}. Choose an empty folder.")
    for name, contents in files.items():
        dest = folder / name
        if not dest.exists():
            with dest.open("xb") as f:
                f.write(contents)
    return folder / "MCP Tap.amxd"


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("folder", type=Path)
    print(build(args.parse_args().folder))
