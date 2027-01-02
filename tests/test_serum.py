"""Serum 2 preset tests on synthetic files. No Live, no Serum, no user presets."""

import hashlib
import json
import os
import struct
import sys

import pytest

from abletonlivemcp import serum
from abletonlivemcp.errors import Invalid
from abletonlivemcp.server import ToolFailure
from abletonlivemcp.tools.synth import (
    live_find_serum_presets,
    live_get_serum_preset,
    live_write_serum_preset,
)

pytest.importorskip("cbor2")
pytest.importorskip("zstandard")


def header(name="Wöb One", author="someone", **extra):
    base = {"fileType": "SerumPreset", "hash": "old", "presetName": name, "presetAuthor": author}
    return {**base, "presetDescription": "deep bass", "tags": ["Bass", "Dark"], **extra}


def make(name="Wöb One", **modules):
    head = header(name)
    tree = {key: value for key, value in head.items() if key != "hash"}
    tree |= {
        "Env0": {"plainParams": {"kParamDecay": 0.1, "kParamCurve1": 50.0}},
        "Env1": {"plainParams": "default"},
        "Oscillator0": {
            "WTOsc0": {"plainParams": {"kParamTablePos": 3.0}, "relativePathToWT": "A/b.wav"},
            "plainParams": {"kParamVolume": 0.5},
        },
        "Oscillator1": {"SampleOsc1": {"plainParams": "default"}, "plainParams": "default"},
        "VoiceFilter0": {"plainParams": {"kParamEnable": 1.0, "kParamType": "L12"}},
        "FXRack0": {
            "FX": [
                {"type": 6, "FXReverb": {"plainParams": {"kParamWet": 20.0}}},
                {"type": 0, "FXDistortion": {"plainParams": "default"}, "kUIParamTab": 1},
            ]
        },
        "Macro0": {"name": "GROWL", "plainParams": {"kParamValue": 10.0}},
        "ModSlot0": {
            "source": [25, 6],
            "destModuleTypeString": "WTOsc",
            "destModuleID": 0,
            "destModuleParamName": "kParamTablePos",
            "plainParams": {"kParamAmount": 40.0},
        },
        "ModSlot1": {
            "source": [3, 0],
            "destModuleTypeString": "FXDistortion",
            "destModuleID": 1,
            "destModuleParamName": "kParamDrive",
            "plainParams": "default",
        },
        "ModSlot2": {"plainParams": "default"},
        "LFO0": {"plainParams": "default", "curveData": [0.1] * 40, "curveDisplayName": "Saw"},
        "future": {"kept": [1, 1.0, True, None, b"\0\1", 2**40]},
    }
    return serum.Preset(head, {**tree, **modules})


def put(path, preset=None):
    path.write_bytes(serum.encode(preset or make()))
    return str(path)


@pytest.fixture
def root(tmp_path, monkeypatch):
    folder = tmp_path / "presets"
    (folder / "Growls").mkdir(parents=True)
    monkeypatch.setenv("ABLETONLIVEMCP_SERUM_ROOTS", str(folder))
    monkeypatch.setattr("abletonlivemcp.server._writable", lambda *a, **k: None)
    return folder


def test_codec_keeps_the_tree_and_header_and_updates_the_hash():
    import cbor2

    raw = serum.encode(make())
    found = serum.parse(raw)
    assert cbor2.dumps(found.tree) == cbor2.dumps(make().tree)
    size = struct.unpack_from("<Q", raw, 9)[0]
    frame = raw[25 + size :]
    assert found.header == {**header(), "hash": hashlib.md5(frame).hexdigest()}
    assert serum.encode(found) == raw


def test_summary_sections_and_comparison(root):
    first = put(root / "one.SerumPreset")
    data = live_get_serum_preset(first)["data"]
    assert data["preset"]["name"] == "Wöb One"
    look = data["summary"]
    assert look["oscillators"][0]["asset"] == "A/b.wav"
    assert look["oscillators"][0]["values"]["Oscillator0/WTOsc0/kParamTablePos"] == 3.0
    assert [o["on"] for o in look["oscillators"]] == [True, False, False, False, False]
    assert [fx["section"] for fx in look["effects"]] == [
        "FXRack0/FX/0/FXReverb",
        "FXRack0/FX/1/FXDistortion",
    ]
    assert look["macros"][0]["name"] == "GROWL"
    assert look["lfos"] == [{"section": "LFO0", "values": {}, "shape": "Saw"}]
    route, second = look["modulations"]
    assert (route["source"], route["scaled_by"]) == ("Macro0", "LFO0")
    assert route["destination"] == "Oscillator0/WTOsc0/kParamTablePos"
    assert second["destination"] == "FXRack0/FX/1/FXDistortion/kParamDrive"
    assert "ModSlot0-2" in data["sections_available"]

    stored = live_get_serum_preset(first, sections=["Env0", "LFO0"])["data"]["stored"]
    assert stored["values"]["Env0/kParamDecay"] == 0.1
    assert stored["values"]["LFO0/curveData"] == "(list of 40 values)"
    assert "kParamAttack" in stored["at_default"]["Env0"]

    other = put(root / "two.SerumPreset", make("Two", Env0={"plainParams": {"kParamDecay": 0.3}}))
    found = live_get_serum_preset(first, compare_to=other)["data"]["comparison"]
    assert found["differences"] == [
        {"path": "Env0/kParamDecay", "this": 0.1, "other": 0.3},
        {"path": "Env0/kParamCurve1", "this": 50.0},
    ]
    for kwargs in ({}, {"compare_to": other}):
        with pytest.raises(ToolFailure, match="section 'Nope'"):
            live_get_serum_preset(first, sections=["Nope"], **kwargs)


def test_write_changes_only_what_was_asked(root):
    source, target = put(root / "one.SerumPreset"), root / "new.SerumPreset"
    before = (root / "one.SerumPreset").read_bytes()
    changes = {
        "Env0/kParamDecay": 0.25,
        "Env1/kParamAttack": 1,
        "FXRack0/FX/1/FXDistortion/kParamDrive": 30.0,
        "Oscillator1/SampleOsc1/kParamWarp": 5.0,
    }
    reply = live_write_serum_preset(source, str(target), changes, name="New", author="me")["data"]
    assert reply["verified"] and not reply["loaded_in_live"]
    assert reply["changes"][:2] == [
        {"path": "Env0/kParamDecay", "before": 0.1, "after": 0.25},
        {"path": "Env1/kParamAttack", "before": None, "after": 1.0},
    ]
    assert any("modulated by Env1" in text for text in reply["warnings"])
    assert any("Oscillator1 is off" in text for text in reply["warnings"])

    expected = make("New").tree
    expected["presetAuthor"] = "me"
    expected["Env0"]["plainParams"]["kParamDecay"] = 0.25
    expected["Env1"]["plainParams"] = {"kParamAttack": 1.0}
    expected["FXRack0"]["FX"][1]["FXDistortion"]["plainParams"] = {"kParamDrive": 30.0}
    expected["Oscillator1"]["SampleOsc1"]["plainParams"] = {"kParamWarp": 5.0}
    written = serum.load(target)
    assert written.tree == expected
    assert (written.header["presetName"], written.header["presetAuthor"]) == ("New", "me")
    assert (root / "one.SerumPreset").read_bytes() == before
    with pytest.raises(ToolFailure, match="exists"):
        live_write_serum_preset(source, str(target), changes)


@pytest.mark.parametrize(
    "changes, message",
    [
        ({}, "at least one change"),
        ({"Env0/kParamDecay": "long"}, "stored as a number"),
        ({"Env0/kParamDecay": True}, "stored as a number"),
        ({"VoiceFilter0/kParamType": 3.0}, "stored as text"),
        ({"Env0/kParamNope": 1.0}, "unknown path"),
        ({"Env9/kParamDecay": 1.0}, "unknown path"),
        ({"FXRack0/FX/7/FXReverb/kParamWet": 1.0}, "unknown path"),
        ({"ModSlot2/kParamAmount": 1.0}, "not connected"),
        ({"LFO0/curveData": 1.0}, "single value"),
        ({"presetName": "x"}, "use name"),
        ({"FXRack0/FX/0/type": 1.0, "FXRack0/FX/00/type": 2.0}, "given twice"),
    ],
)
def test_write_refuses_bad_changes(root, changes, message):
    source, target = put(root / "one.SerumPreset"), root / "new.SerumPreset"
    with pytest.raises(ToolFailure, match=message):
        live_write_serum_preset(source, str(target), changes)
    assert not target.exists()


def test_find_matches_all_words_and_ranks_names_first(root, monkeypatch):
    put(root / "a.SerumPreset", make("Something"))
    put(root / "Growls" / "deep.SerumPreset", make("Deep Bass"))
    (root / "Growls" / "old bass.fxp").write_bytes(b"CcnK")
    (root / "broken.SerumPreset").write_bytes(b"junk")
    data = live_find_serum_presets("bass")["data"]
    assert [os.path.basename(row["file"]) for row in data["presets"]] == [
        "deep.SerumPreset",
        "old bass.fxp",
        "a.SerumPreset",
    ]
    assert data["presets"][1]["synth"] == "Serum 1"
    assert (data["files_searched"], data["unreadable"]) == (4, 1)
    assert live_find_serum_presets("growls someone")["data"]["total"] == 1
    page = live_find_serum_presets("", limit=2, offset=1)["data"]
    assert (len(page["presets"]), page["total"], page["next_offset"]) == (2, 4, 3)
    with monkeypatch.context() as patch:  # unchanged files come from the cache
        patch.setattr(serum, "read_header", lambda fh: pytest.fail("read again"))
        assert live_find_serum_presets("bass")["data"]["total"] == 3
    put(root / "a.SerumPreset", make("Changed to a longer name"))
    assert live_find_serum_presets("longer")["data"]["total"] == 1


def container(body, size=None, encoding=2):
    import zstandard

    text = json.dumps(header()).encode()
    sizes = struct.pack("<II", len(body) if size is None else size, encoding)
    frame = zstandard.ZstdCompressor().compress(body)
    return serum.MAGIC + struct.pack("<Q", len(text)) + text + sizes + frame


def test_damaged_and_hostile_files_refuse():
    good = serum.encode(make())
    cases = [
        (b"CcnK" + good, "signature"),
        (good[:12], "truncated"),
        (good[:60], "truncated"),
        (good[:-20], "truncated|damaged"),
        (serum.MAGIC + struct.pack("<Q", 2**40), "too large"),
        (container(b"\xa0", encoding=3), "encoding 3"),
        (container(b"\0" * 5_000_000, size=100), "size is wrong"),
        (container(b"\xa0", size=2**31), "more than"),
        (container(b"\xff"), "CBOR"),
        (container(b"\x80"), "not an object"),
        (container(b"\xa1\x61a" + b"\x81" * 60 + b"\0"), "nested"),
        (container(b"\xd8\x1c\xa1\x61a\xd8\x1d\0"), "nested|more values|CBOR|unsupported"),
    ]
    for raw, message in cases:
        with pytest.raises(Invalid, match=message):
            serum.parse(raw)


def test_paths_outside_the_roots_and_a_missing_extra_refuse(root, tmp_path, monkeypatch):
    inside, outside = put(root / "one.SerumPreset"), put(tmp_path / "out.SerumPreset")
    with pytest.raises(ToolFailure, match="outside the allowed roots"):
        live_get_serum_preset(outside)
    with pytest.raises(ToolFailure, match="outside the allowed roots"):
        live_write_serum_preset(inside, str(tmp_path / "new.SerumPreset"), {"Env0/kParamDecay": 1})
    monkeypatch.setitem(sys.modules, "cbor2", None)
    with pytest.raises(ToolFailure, match=r"zx-ableton-live-mcp\[serum\]"):
        live_get_serum_preset(inside)
    assert live_find_serum_presets("one")["data"]["total"] == 1  # needs no extra
    monkeypatch.delenv("ABLETONLIVEMCP_SERUM_ROOTS")
    with pytest.raises(ToolFailure, match="ABLETONLIVEMCP_SERUM_ROOTS"):
        live_find_serum_presets("one")
