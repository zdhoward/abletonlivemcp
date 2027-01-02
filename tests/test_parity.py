"""The arrange, bounce, object, device-extra, shape and snapshot tools on small fakes of Live."""

from types import SimpleNamespace

import pytest

from abletonlivemcp import automation_shapes, bounce_files
from abletonlivemcp.errors import Invalid
from abletonlivemcp.models_clips import Shape
from abletonlivemcp.tools import snapshots
from test_autorecord import AutoRig
from test_batch3_dom import Clip, Track, bad, item, ok, refs
from test_batch3_dom import env as clip_env  # noqa: F401 - fixture
from test_devices_v2 import D, P
from test_devices_v2 import env as device_env  # noqa: F401 - fixture
from test_devices_v2 import ref as device_ref
from test_meter_range import rejected

# ---- the Arrangement -----------------------------------------------------------------------


class Piece(Clip):
    """A timeline clip: with looping off, its loop end is its end."""

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        if name == "loop_end" and not self.looping and hasattr(self, "end_time"):
            self.end_time = self.start_time + value - self.loop_start


class Timeline(Track):
    """Like Live, a copy trims or removes what it lands on."""

    def duplicate_clip_to_arrangement(self, clip, at):
        new = Piece(clip.end_time - clip.start_time, start=at)
        new.name = clip.name
        kept = []
        for old in self.arrangement_clips:
            if old.start_time < at < old.end_time:
                old.end_time = at
            elif at <= old.start_time < new.end_time:
                if old.end_time <= new.end_time:
                    continue
                old.start_time = new.end_time
            kept.append(old)
        self.arrangement_clips = [*kept, new]
        return new


@pytest.fixture
def line(clip_env):  # noqa: F811
    song, dispatch = clip_env
    song.record_mode = False
    song.tracks = [Timeline("A"), Timeline("B"), Timeline("Aud", midi=False)]
    song.tracks[0].arrangement_clips = [Piece(8.0, start=0.0), Piece(4.0, start=16.0)]
    return song, dispatch


def spans(track):
    return sorted((c.start_time, c.end_time) for c in track.arrangement_clips)


def arrange(dispatch, at, fields, other=None):
    """Edit clip ``at`` of track 0; ``other``: the track it goes to."""
    (r,) = refs(dispatch, {"kind": "arr_clip", "track": 0, "arrangement": at})
    target, to = item(r, **fields), []
    if other is not None:
        target["other_track"] = True
        to = refs(dispatch, {"kind": "track", "track": other})
    return dispatch("arrange_clips", {"targets": [target], "to_tracks": to})


def test_split_move_and_resize_clips_of_the_timeline(line):
    song, dispatch = line
    a, b = song.tracks[:2]
    ok(arrange(dispatch, 0, {"split_at": 3}))
    assert spans(a) == [(0, 3), (3, 8), (16, 20)]
    ok(arrange(dispatch, 2, {"move_to": 17}))  # over its own old place
    assert spans(a) == [(0, 3), (3, 8), (17, 21)]
    ok(arrange(dispatch, 2, {"end_at": 30}))
    assert spans(a)[-1] == (17, 30)
    ok(arrange(dispatch, 0, {"move_to": 40}, 1))
    assert spans(a) == [(3, 8), (17, 30)] and spans(b) == [(40, 43)]


def test_an_edit_that_would_cover_another_clip_changes_nothing(line):
    song, dispatch = line
    before = spans(song.tracks[0])
    for fields in ({"move_to": 14}, {"end_at": 17}):
        assert arrange(dispatch, 0, fields)["code"] == "overlap"
    for fields, other, match in (
        ({"move_to": 0}, 2, "cannot hold MIDI"),
        ({"split_at": 8}, None, "inside the clip"),
        ({"split_at": 4, "end_at": 6}, None, "give one of"),
    ):
        with pytest.raises(ValueError, match=match):
            arrange(dispatch, 0, fields, other)
    assert spans(song.tracks[0]) == before


def test_copy_a_range_cuts_at_its_edges_and_repeats(line):
    song, dispatch = line
    (a, b) = refs(dispatch, {"kind": "track", "track": 0}, {"kind": "track", "track": 1})
    params = {"targets": [a], "to_tracks": [], "start": 4, "end": 18, "to": 32, "times": 2}
    ok(dispatch("copy_arrangement", params))
    copies = [(32, 36), (44, 46), (46, 50), (58, 60)]
    assert spans(song.tracks[0]) == [(0, 8), (16, 20), *copies]
    ok(dispatch("copy_arrangement", {**params, "to_tracks": [b], "to": 0, "times": 1}))
    assert spans(song.tracks[1]) == [(0, 4), (12, 14)]
    bad(dispatch, "copy_arrangement", {**params, "start": 9, "end": 15}, "no clip lies")


# ---- bounce --------------------------------------------------------------------------------


class Source:
    def __init__(self, name, track=None):
        self.display_name, self.attached_object = name, track


class Lane:
    """A new audio track. Live fills its input list a moment after it was created."""

    can_be_armed, has_audio_output, implicit_arm = True, True, False

    def __init__(self, song):
        self.song, self.arm, self.arrangement_clips, self.reads = song, False, [], 0
        self.input_routing_type = self.input_routing_channel = None
        self.available_input_routing_channels = [Source("Pre FX"), Source("Post Mixer")]

    @property
    def available_input_routing_types(self):
        self.reads += 1
        if self.reads < 3 or self.song.no_inputs:
            return []
        return [Source("Resampling"), *(Source(t.name, t) for t in self.song.tracks)]


class BounceRig(AutoRig):
    def __init__(self):
        super().__init__()
        song = self.song
        song.no_inputs, song.made, song.view = False, [], SimpleNamespace(selected_track=None)

        def create(_index):
            lane = Lane(song)
            song.tracks.append(lane)
            song.made.append(lane)

        song.create_audio_track = create
        song.delete_track = lambda i: song.tracks.pop(i)

    def call(self, start=100, end=104, tracks=("master", 1)):
        params = {"generation": self.gen, "start": start, "end": end, "tracks": list(tracks)}
        return self.d("bounce", params)

    def tick(self, seconds=0.1):
        was = self.song.record_mode
        snap = super().tick(seconds)
        if self.song.record_mode and not was:
            self.since = self.song.current_song_time
        for lane in self.song.made:
            if self.song.record_mode and lane.arm:
                lane.arrangement_clips = [self.clip(lane)]
        return snap

    def clip(self, lane):
        return SimpleNamespace(
            start_time=self.since,
            end_time=self.song.current_song_time + 1,
            start_marker=0.0,
            warping=True,
            sample_rate=48000.0,
            file_path=f"C:/rec/{lane.name}.wav",
            beat_to_sample_time=lambda beat: beat * 24000.0,
        )


def test_bounce_records_main_and_a_stem_and_removes_its_tracks():
    rig = BounceRig()
    before = list(rig.song.tracks)
    rig.begin()
    snap = rig.run()
    assert snap["state"] == "ready", snap
    assert rig.song.tracks == before and not rig.song.record_mode and not rig.song.is_playing
    main, stem = rig.song.made
    assert main.input_routing_type.display_name == "Resampling"
    assert stem.input_routing_type.attached_object is before[1]
    assert stem.input_routing_channel.display_name == "Post Mixer"
    rows = snap["result"]["files"]
    assert [r["track"] for r in rows] == ["master", 1]
    for row in rows:  # 4 beats at 120 BPM, in seconds of the file
        assert row["to"] - row["from"] == pytest.approx(2.0)
        assert row["from"] == pytest.approx((100 - rig.since) / 2)


def test_bounce_without_an_input_or_with_an_armed_track_plays_nothing():
    rig = BounceRig()
    before = list(rig.song.tracks)
    rig.song.no_inputs = True
    rig.song.start_playing = lambda: pytest.fail("played")
    rig.begin()
    rejected(rig.run(), "no_input")
    assert rig.song.tracks == before
    rig.song.tracks[0].arm = True
    assert rig.call()["code"] == "track_armed" and rig.song.tracks == before


def test_a_bounce_file_is_cut_to_the_exact_samples(tmp_path):
    np = pytest.importorskip("numpy")
    sf = pytest.importorskip("soundfile")
    folder = tmp_path / "Recorded"
    folder.mkdir()
    audio = np.zeros(48000)
    audio[24000] = 0.5
    source = folder / "take.wav"
    sf.write(source, audio, 48000, subtype="PCM_24")
    row = {"track": 1, "name": "Ba/ss", "file": str(source), "from": 0.25, "to": 0.75}
    for name in ("Ba_ss.wav", "Ba_ss 2.wav"):
        out = bounce_files.cut(row)
        assert out["file"] == str(tmp_path / "Bounces" / name) and not out["silent"]
    data, rate = sf.read(out["file"])
    assert (len(data), rate, int(abs(data).argmax())) == (24000, 48000, 12000)
    with pytest.raises(Invalid, match="whole range"):
        bounce_files.cut({**row, "to": 1.5})


# ---- any object ----------------------------------------------------------------------------


def test_objects_are_read_and_edited_by_path_but_never_deleted(line):
    song, dispatch = line
    out = dispatch("object_read", {"path": "song tracks 0", "properties": ["name"]})
    assert out["type"] == "Timeline" and out["properties"] == {"name": "A"}
    full = dispatch("object_read", {"path": "song tracks 0", "describe": True})
    assert "name" in full["members"] and "delete_clip" in full["functions"]
    edit = {"generation": dispatch("session_info", {})["generation"], "path": "song tracks 0"}
    out = dispatch("object_edit", {**edit, "properties": {"name": "Z"}})
    assert song.tracks[0].name == "Z" and out["results"][0]["was"] == "A"
    call = {**edit, "function": "create_midi_clip", "args": [32, 4]}
    assert dispatch("object_edit", call)["function"] == "create_midi_clip"
    assert spans(song.tracks[0])[-1] == (32, 36)
    blocked = {**edit, "function": "delete_clip", "args": [{"path": "song tracks 0"}]}
    assert dispatch("object_edit", blocked)["code"] == "blocked_member"
    bad(dispatch, "object_read", {"path": "song __class__"}, "not a public member")
    bad(dispatch, "object_read", {"path": "song settle"}, "only follow")


# ---- devices -------------------------------------------------------------------------------


def test_duplicate_devices_puts_each_copy_after_its_source(device_env):  # noqa: F811
    song, _app, d = device_env
    track = song.tracks[0]
    track.devices = [D("One"), D("Two")]
    track.duplicate_device = lambda i: track.devices.insert(i + 1, D(track.devices[i].name))
    targets = [
        {"kind": "device", "ref": device_ref(d, "device", 0, [i]), "expect_name": n}
        for i, n in ((1, "Two"), (0, "One"))
    ]
    out = d("duplicate_devices", {"targets": targets})
    assert out["status"] == "complete", out
    assert [x.name for x in track.devices] == ["One", "One", "Two", "Two"]


def extras(d, **fields):
    return d("set_device_extras", {"device": device_ref(d, "device", 0, [0]), **fields})


def test_device_properties_take_a_choice_by_name_and_refuse_others(device_env):  # noqa: F811
    song, _app, d = device_env
    dev = D("Reverb")
    dev.ir_category_index, dev.ir_category_list = 0, ["Halls", "Rooms"]
    song.tracks[0].devices = [dev]
    extras(d, properties={"ir_category_index": "rooms"})
    assert dev.ir_category_index == 1
    for wanted, match in (({"ir_category_index": "Caves"}, "choices"), ({"nope": 1}, "not one of")):
        with pytest.raises(ValueError, match=match):
            extras(d, properties=wanted)
    assert dev.ir_category_index == 1


def test_sidechain_source_switches_the_compressor(device_env):  # noqa: F811
    song, _app, d = device_env
    dev = D("Compressor")
    dev.parameters = [P("S/C On", 0.0, 0.0, 1.0)]
    dev.available_input_routing_types = [Source("No Input"), Source("Kick", song.tracks[1])]
    dev.available_input_routing_channels = [Source("Pre FX"), Source("Post FX")]
    dev.input_routing_type = dev.available_input_routing_types[0]
    dev.input_routing_channel = dev.available_input_routing_channels[0]
    song.tracks[0].devices = [dev]
    extras(d, sidechain={"source": 1, "channel": "Post FX"})
    assert dev.input_routing_type.display_name == "Kick" and dev.parameters[0].value == 1
    assert dev.input_routing_channel.display_name == "Post FX"
    extras(d, sidechain={"source": None})
    assert dev.parameters[0].value == 0


# ---- shapes --------------------------------------------------------------------------------


def test_shapes_become_points_that_glide_or_steps_that_hold():
    ramp = Shape(kind="ramp", low=0.2, high=0.8)
    rows, glide = automation_shapes.points(ramp, 4, 8)
    assert glide and rows[0] == {"time": 4, "value": 0.2}
    assert rows[-1]["value"] == pytest.approx(0.8, abs=1e-3)
    sine = Shape(kind="sine", low=0, high=1, cycle=4)
    by_time = {r["time"]: r["value"] for r in automation_shapes.points(sine, 0, 8)[0]}
    assert [by_time[t] for t in (0, 1, 2, 4, 6)] == pytest.approx([0, 0.5, 1, 0, 1], abs=1e-6)
    square = Shape(kind="square", low=0, high=1, cycle=2)
    rows, glide = automation_shapes.points(square, 0, 4)
    assert not glide and [r["value"] for r in rows] == [1, 0, 1, 0]
    steps = automation_shapes.steps(ramp, 0, 4)
    assert len(steps) == 64 and sum(s["length"] for s in steps) == pytest.approx(4)
    for cycle in (None, 0.01):
        with pytest.raises(Invalid):
            automation_shapes.points(Shape(kind="sine", low=0, high=1, cycle=cycle), 0, 64)


# ---- snapshots -----------------------------------------------------------------------------


def sound(volume=0.85, cutoff=0.5):
    device = {"path": [0], "name": "Filter", "class_name": "AutoFilter"}
    device["parameters"] = [[1, "Cutoff", cutoff, f"{cutoff}"]]
    mixer = {"volume": volume, "pan": 0.0, "sends": [0.1], "activator": True}
    return [{"track": 0, "name": "Bass", "kind": "track", "mixer": mixer, "devices": [device]}]


def test_a_snapshot_compares_and_goes_back(monkeypatch, tmp_path):
    monkeypatch.setenv("ABLETONLIVEMCP_DATA_DIR", str(tmp_path))
    live, sent = {"now": sound()}, []
    monkeypatch.setattr(snapshots, "_take", lambda _tracks: live["now"])
    snapshots.live_snapshot("save", "first")
    with pytest.raises(Exception, match="exists"):
        snapshots.live_snapshot("save", "first")
    live["now"] = sound(0.7, 0.9)
    _saved, rows, missing = snapshots._against("first", None)
    assert [(r.get("mixer") or r["parameter"], r["was"], r["now"]) for r in rows] == [
        ("volume", 0.85, 0.7),
        ("Cutoff", 0.5, 0.9),
    ] and not missing

    def call(method, params):
        sent.append((method, params))
        live["now"] = sound()

    param = {"name": "Cutoff", "min": 0, "max": 1, "ref": "p1", "is_enabled": True}
    monkeypatch.setattr(snapshots, "_call", call)
    monkeypatch.setattr(snapshots, "issue_refs", lambda s: [{"kind": "track", "ref": "t"}] * len(s))
    monkeypatch.setattr(snapshots.chain, "read_parameters", lambda *_a: ({}, [{}, param]))
    snapshots.live_recall_snapshot("first")
    assert sent == [
        ("set_mixer", {"targets": [{"volume": 0.85, "kind": "track", "ref": "t"}]}),
        ("set_device_parameters", {"writes": [{"parameter": "p1", "value": 0.5}]}),
    ]


def test_a_moved_device_is_named_and_a_reserved_file_name_refuses(monkeypatch, tmp_path):
    monkeypatch.setenv("ABLETONLIVEMCP_DATA_DIR", str(tmp_path))
    gone = sound()
    gone[0]["devices"] = []
    assert "not at its place" in snapshots._differences(sound()[0], gone[0])[1][0]
    with pytest.raises(Invalid, match="file name"):
        snapshots._file("con")
