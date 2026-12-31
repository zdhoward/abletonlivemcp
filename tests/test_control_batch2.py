"""Batch 2 (session, tracks, scenes, recording, song extras, view): one small fake-Live test per
feature, through the real bridge gate (``make_dispatch``) and the host tool functions."""

import sys
from pathlib import Path
from typing import get_args

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "remote_script"))

from AbletonLiveMCP import dom_tracks  # noqa: E402
from AbletonLiveMCP.handlers import make_dispatch  # noqa: E402
from abletonlivemcp.models_control import RecordAction  # noqa: E402
from AbletonLiveMCP.safety import Safety  # noqa: E402

# ---- fake Live -----------------------------------------------------------------------------


class Param:
    """A volume-like parameter whose display is a monotonic dB curve."""

    def __init__(self, value=0.85, lo=0.0, hi=1.0, db=True):
        self.value, self.min, self.max, self.db = value, lo, hi, db

    def str_for_value(self, v):
        if not self.db:
            return f"{v:.2f}"
        return "-inf dB" if v <= 0 else f"{(v - 0.85) * 80:.2f} dB"  # 0.85 -> 0 dB, 1 -> +12


class Mixer:
    def __init__(self, master=False):
        self.volume, self.panning = Param(), Param(0.0, -1.0, 1.0, db=False)
        self.sends = [Param(0.0)]
        self.track_activator = Param(1.0, 0.0, 1.0, db=False)
        self.crossfade_assign = 1
        if master:
            self.crossfader = Param(0.0, -1.0, 1.0, db=False)
            self.cue_volume = Param()


class RoutingType:
    def __init__(self, name):
        self.display_name = name


class Slot:
    def __init__(self):
        self.has_clip, self.clip = False, None
        self.is_playing = self.is_triggered = False
        self.fired = 0

    def fire(self):
        self.fired += 1
        self.is_triggered = True

    def stop(self):
        self.is_triggered = False


class Track:
    def __init__(self, name, scenes=2, midi=True):
        self.name, self.color_index, self.has_midi_input = name, 0, midi
        self.mute = self.solo = self.arm = False
        self.can_be_armed, self.is_foldable, self.fold_state = True, False, 0
        self.current_monitoring_state = 1
        self.devices, self.mixer_device = [], Mixer()
        self.clip_slots = [Slot() for _ in range(scenes)]
        self.group_track = None
        self.available_output_routing_types = [RoutingType("Master"), RoutingType("Sends Only")]
        self.output_routing_type = self.available_output_routing_types[0]
        self.available_output_routing_channels = [RoutingType("Track In")]
        self.output_routing_channel = self.available_output_routing_channels[0]
        self.stopped = 0

    def stop_all_clips(self):
        self.stopped += 1


class Scene:
    def __init__(self, name):
        self.name, self.color_index, self.is_triggered = name, 0, False
        self.tempo, self.tempo_enabled = 120.0, False
        self.time_signature_numerator = self.time_signature_denominator = 4
        self.time_signature_enabled = False

    def fire(self):
        self.is_triggered = True


class Groove:
    def __init__(self, name):
        self.name = name
        self.timing_amount = self.quantization_amount = 0.0
        self.random_amount = self.velocity_amount = 0.0


class SongView:
    def __init__(self):
        self.selected_track = self.selected_scene = self.detail_clip = None
        self.highlighted_clip_slot = None


class Song:
    def __init__(self):
        self.tempo, self.is_playing, self.current_song_time = 120.0, False, 0.0
        self.signature_numerator = self.signature_denominator = 4
        self.metronome, self.loop, self.loop_start, self.loop_length = False, False, 0.0, 16.0
        self.song_length = 64.0
        self.punch_in = self.punch_out = False
        self.root_note, self.scale_name, self.scale_mode = 0, "Major", False
        self.groove_amount, self.swing_amount = 1.0, 0.0
        self.clip_trigger_quantization, self.midi_recording_quantization = 4, 0
        self.is_ableton_link_enabled = self.is_ableton_link_start_stop_sync_enabled = False
        self.count_in_duration = 0
        self.session_record = self.record_mode = self.arrangement_overdub = False
        self.groove_pool = type("Pool", (), {"grooves": [Groove("Swing 16")]})()
        self.tracks = [Track("A"), Track("B")]
        self.return_tracks = [Track("Rev", midi=False)]
        self.master_track = Track("Master", midi=False)
        self.master_track.mixer_device = Mixer(master=True)
        self.scenes = [Scene("Intro"), Scene("Verse")]
        self.cue_points = []
        self.view = SongView()
        self.history, self.redone = [], []

    # undo
    @property
    def can_undo(self):
        return bool(self.history)

    @property
    def can_redo(self):
        return bool(self.redone)

    def undo(self):
        self.redone.append(self.history.pop())

    def redo(self):
        self.history.append(self.redone.pop())

    # transport
    def start_playing(self):
        self.is_playing = True

    def stop_playing(self):
        self.is_playing = False

    def jump_by(self, beats):
        self.current_song_time += beats

    # structure
    def create_midi_track(self, i):
        self.tracks.insert(len(self.tracks) if i == -1 else i, Track("new midi"))

    def create_audio_track(self, i):
        self.tracks.insert(len(self.tracks) if i == -1 else i, Track("new audio", midi=False))

    def create_return_track(self):
        self.return_tracks.append(Track("new return", midi=False))

    def delete_track(self, i):
        del self.tracks[i]

    def delete_return_track(self, i):
        del self.return_tracks[i]

    def duplicate_track(self, i):
        self.tracks.insert(i + 1, Track(self.tracks[i].name + " copy"))

    def create_scene(self, i):
        scene = Scene("")
        self.scenes.insert(len(self.scenes) if i == -1 else i, scene)
        for t in self.tracks:
            t.clip_slots.append(Slot())

    def delete_scene(self, i):
        del self.scenes[i]

    def duplicate_scene(self, i):
        self.scenes.insert(i + 1, Scene(self.scenes[i].name + " copy"))


class AppView:
    def __init__(self):
        self.visible = {"Session"}
        self.focused_document_view = "Session"

    def is_view_visible(self, name):
        return name in self.visible

    def show_view(self, name):
        self.visible.add(name)

    def hide_view(self, name):
        self.visible.discard(name)


class Item:
    def __init__(self, name, children=(), loadable=False):
        self.name, self.children = name, list(children)
        self.is_folder, self.is_loadable = bool(children), loadable


class Browser:
    def __init__(self):
        self.samples = Item("root", [Item("Kick.wav", loadable=True)])
        self.previewed = None

    def preview_item(self, item):
        self.previewed = item

    def stop_preview(self):
        self.previewed = None


class App:
    def __init__(self):
        self.view, self.browser = AppView(), Browser()

    def get_major_version(self):
        return 12

    def get_minor_version(self):
        return 2

    def get_bugfix_version(self):
        return 0

    def get_build_id(self):
        return "abc123"

    def get_variant(self):
        return "Suite"


@pytest.fixture
def live():
    song, app = Song(), App()
    d = make_dispatch(lambda: song, app, Safety(lambda: song, policy=lambda: False))
    gen = d("session_info", {})["generation"]
    return song, app, d, gen


def refs(d, *selectors):
    return [r["ref"] for r in d("ref_issue", {"targets": list(selectors)})["refs"]]


# ---- session -------------------------------------------------------------------------------


def test_hello_reports_build_variant_and_capabilities(live):
    _s, _a, d, _g = live
    out = d("hello", {})
    assert out["build_id"] == "abc123" and out["variant"] == "Suite"
    assert out["read_only"] is False and out["dev_probes"] is False
    assert out["capability_report"]["song.count_in"]["state"] == "unsupported"
    assert out["capability_report"]["track.routing"]["state"] == "unverified"


def test_get_session_sections(live):
    song, _a, d, _g = live
    song.groove_pool.grooves[0].base = "sixteenth"
    out = d("get_session", {"include": ["loop", "groove", "link", "extras"]})
    assert out["loop"] == {"on": False, "start": 0.0, "length": 16.0}
    assert out["grooves"][0]["name"] == "Swing 16"
    assert out["grooves"][0]["base"] == "sixteenth"
    assert out["link"] == {"link_enabled": False, "link_start_stop_sync": False}
    assert out["count_in_duration"] == 0 and "scale" not in out


def test_set_session_validates_all_before_writing(live):
    song, _a, d, g = live
    with pytest.raises(ValueError):
        d("set_session", {"generation": g, "tempo": 130, "signature": [4, 3]})
    assert song.tempo == 120.0  # nothing applied
    out = d(
        "set_session",
        {
            "generation": g,
            "tempo": 128.0,
            "loop": {"on": True, "length": 8},
            "punch": {"in": True},
            "scale": {"root_note": 9, "scale_name": "Minor"},
            "link_enabled": True,
            "grooves": [{"index": 0, "timing_amount": 50}],
        },
    )
    assert out["status"] == "complete" and out["mismatched"] == []
    assert song.loop and song.loop_length == 8 and song.punch_in and song.root_note == 9
    assert song.is_ableton_link_enabled and song.groove_pool.grooves[0].timing_amount == 50


def test_set_session_loop_stays_inside_the_song(live):
    song, _a, d, g = live
    with pytest.raises(ValueError, match="beat 65.*song at beat 64"):
        d("set_session", {"generation": g, "tempo": 130, "loop": {"start": 1, "length": 64}})
    assert (song.tempo, song.loop_start, song.loop_length) == (120.0, 0.0, 16.0)
    song.loop_length = 60.0  # moving later must shorten first, moving earlier must move first
    for start, length, order in ((32, 32, ["length", "start"]), (0, 64, ["start", "length"])):
        out = d("set_session", {"generation": g, "loop": {"start": start, "length": length}})
        assert [r["field"] for r in out["applied"]] == [f"loop.{k}" for k in order]


def test_set_session_refuses_count_in_and_tuning(live):
    song, _a, d, g = live
    for field in ("count_in", "tuning"):
        out = d("set_session", {"generation": g, field: 1, "tempo": 99})
        assert out["code"] == "unsupported" and song.tempo == 120.0


def test_transport_jump_and_unverified_flag(live):
    song, _a, d, g = live
    out = d("transport", {"generation": g, "action": "jump_by", "beats": 4})
    assert song.current_song_time == 4 and out["unverified"] == ["transport.jump_by"]
    out = d("transport", {"generation": g, "action": "next_cue"})
    assert out["code"] == "unsupported"  # the fake Song has no jump_to_next_cue


def test_a_failed_transport_readback_keeps_the_receipt(live, monkeypatch):
    """R6: the jump happened, so a readback that raises (even a ValueError) is a field."""
    song, _a, d, g = live

    def broken(_self):
        raise ValueError("C:/private/path")

    monkeypatch.setattr(type(song), "tempo", property(broken), raising=False)
    out = d("transport", {"generation": g, "action": "jump_by", "beats": 4})
    assert song.current_song_time == 4 and out["action"] == "jump_by"
    assert out["readback_error"] == "ValueError: readback_failed" and "tempo" not in out


def test_undo_and_redo_steps(live):
    song, _a, d, g = live
    song.history = [1, 2]
    out = d("undo", {"generation": g, "action": "undo", "steps": 5})
    assert out["done"] == 2 and out["status"] == "partial" and song.can_redo
    out = d("undo", {"generation": g, "action": "redo"})
    assert out["done"] == 1
    song.history, song.redone = [], []
    assert d("undo", {"generation": g})["code"] == "nothing_to_undo"


# ---- tracks and mixer ----------------------------------------------------------------------


def test_get_tracks_includes_returns_master_and_routing(live):
    _s, _a, d, _g = live
    out = d("get_tracks", {"include": ["mixer", "routing"]})
    sels = [r["track"] for r in out["tracks"]]
    assert sels == [0, 1, "return:0", "master"]
    assert out["tracks"][0]["output_routing"]["available"] == ["Master", "Sends Only"]
    assert "crossfader" in out["tracks"][3]["mixer"]


def test_create_tracks_batch(live):
    song, _a, d, g = live
    out = d(
        "create_tracks",
        {
            "generation": g,
            "tracks": [
                {"kind": "audio", "index": 0, "name": "Vox"},
                {"kind": "return", "name": "Dly"},
            ],
        },
    )
    assert [i["track"] for i in out["applied"]] == [0, "return:1"]
    assert song.tracks[0].name == "Vox" and song.return_tracks[1].name == "Dly"


def test_set_tracks_fields_and_routing_allowlist(live):
    song, _a, d, _g = live
    (ref,) = refs(d, {"kind": "track", "track": 0})
    bad = {"kind": "track", "ref": ref, "output_routing": {"type": "Nowhere"}}
    with pytest.raises(ValueError):
        d("set_tracks", {"targets": [bad]})
    item = {
        "kind": "track",
        "ref": ref,
        "expect_name": "A",
        "name": "Lead",
        "monitoring": "in",
        "output_routing": {"type": "Sends Only"},
    }
    out = d("set_tracks", {"targets": [item]})
    assert out["status"] == "complete"
    assert song.tracks[0].name == "Lead" and song.tracks[0].current_monitoring_state == 0
    assert song.tracks[0].output_routing_type.display_name == "Sends Only"


def test_set_tracks_expect_name_mismatch(live):
    song, _a, d, _g = live
    (ref,) = refs(d, {"kind": "track", "track": 1})
    out = d(
        "set_tracks", {"targets": [{"kind": "track", "ref": ref, "expect_name": "X", "mute": True}]}
    )
    assert out["code"] == "name_mismatch" and not song.tracks[1].mute


def test_db_bisection_within_tolerance():
    param, budget = Param(), dom_tracks._Budget()
    value = dom_tracks.db_to_value(param, -6.0, budget, "t")
    shown = dom_tracks.parse_db(param.str_for_value(value))
    assert abs(shown - -6.0) <= dom_tracks.DB_TOLERANCE
    with pytest.raises(ValueError):
        dom_tracks.db_to_value(param, 20.0, budget, "t")


def test_set_mixer_db_pan_send_and_master(live):
    song, _a, d, _g = live
    track_ref, master_ref = refs(
        d, {"kind": "track", "track": 0}, {"kind": "master", "track": "master"}
    )
    out = d(
        "set_mixer",
        {
            "targets": [
                {"kind": "track", "ref": track_ref, "volume_db": -6, "pan": -0.5, "crossfade": "A",
                 "sends": [{"send": 0, "db": -12}]},
                {"kind": "master", "ref": master_ref, "crossfader": 0.25},
            ]
        },
    )  # fmt: skip
    assert out["status"] == "complete" and out["mismatched"] == []
    mixer = song.tracks[0].mixer_device
    assert mixer.panning.value == -0.5 and mixer.crossfade_assign == 0
    assert song.master_track.mixer_device.crossfader.value == 0.25


def test_delete_and_duplicate_tracks(live):
    song, _a, d, _g = live
    r0, r1 = refs(d, {"kind": "track", "track": 0}, {"kind": "return_track", "track": "return:0"})
    out = d(
        "delete_tracks",
        {"targets": [{"kind": "track", "ref": r0, "expect_name": "A"},
                     {"kind": "return_track", "ref": r1, "expect_name": "Rev"}]},
    )  # fmt: skip
    assert out["status"] == "complete" and [t.name for t in song.tracks] == ["B"]
    assert song.return_tracks == []
    (ref,) = refs(d, {"kind": "track", "track": 0})
    with pytest.raises(ValueError):  # the last regular track stays
        d("delete_tracks", {"targets": [{"kind": "track", "ref": ref}]})
    out = d("duplicate_tracks", {"targets": [{"kind": "track", "ref": ref}]})
    assert out["applied"][0]["track"] == 1 and song.tracks[1].name == "B copy"


def test_track_batches_stay_inside_the_bridge_deadline(live):
    """R10: a batch Live cannot finish within the request budget refuses before any write."""
    song, _a, d, g = live
    before = len(song.tracks)
    with pytest.raises(ValueError, match="at most 32"):
        d("create_tracks", {"tracks": [{"kind": "midi"}] * 33, "generation": g})
    (ref,) = refs(d, {"kind": "track", "track": 0})
    with pytest.raises(ValueError, match="at most 16"):
        d("duplicate_tracks", {"targets": [{"kind": "track", "ref": ref}] * 17})
    assert len(song.tracks) == before


# ---- scenes and launch ---------------------------------------------------------------------


def test_scenes_create_set_and_read(live):
    song, _a, d, g = live
    d("create_scenes", {"generation": g, "scenes": [{"name": "Out", "tempo": 90}]})
    assert song.scenes[2].name == "Out" and song.scenes[2].tempo_enabled
    (ref,) = refs(d, {"kind": "scene", "scene": 0})
    d("set_scenes", {"targets": [{"ref": ref, "expect_name": "Intro", "signature": [3, 4]}]})
    rows = d("get_scenes", {"scenes": [0, 2]})["scenes"]
    assert rows[0]["signature"] == [3, 4] and rows[1]["tempo"] == 90


def test_launch_and_state(live):
    song, _a, d, _g = live
    scene, track = refs(d, {"kind": "scene", "scene": 1}, {"kind": "track", "track": 1})
    d("launch", {"action": "fire", "targets": [{"kind": "scene", "ref": scene}]})
    d("launch", {"action": "stop", "targets": [{"kind": "track", "ref": track}]})
    assert song.scenes[1].is_triggered and song.tracks[1].stopped == 1
    with pytest.raises(ValueError):  # a track only stops
        d("launch", {"action": "fire", "targets": [{"kind": "track", "ref": track}]})
    state = d("launch_state", {"targets": [{"kind": "scene", "scene": 1}]})["targets"]
    assert state[0]["is_triggered"] is True


def test_delete_and_duplicate_scenes(live):
    song, _a, d, _g = live
    (ref,) = refs(d, {"kind": "scene", "scene": 0})
    d("duplicate_scenes", {"targets": [{"ref": ref}]})
    assert [s.name for s in song.scenes] == ["Intro", "Intro copy", "Verse"]
    (ref,) = refs(d, {"kind": "scene", "scene": 2})
    out = d("delete_scenes", {"targets": [{"ref": ref, "expect_name": "Verse"}]})
    assert out["applied"][0]["name"] == "Verse" and len(song.scenes) == 2


# ---- recording and view --------------------------------------------------------------------


def test_record_is_bounded_and_restores(live):
    song, _a, d, g = live
    with pytest.raises(ValueError):  # turning on needs a length
        d("record", {"generation": g, "action": "session_record", "value": True})
    with pytest.raises(ValueError):  # 64 beats at 120 BPM is 32 s
        d("record", {"generation": g, "action": "session_record", "value": True, "length": 64})
    out = d("record", {"generation": g, "action": "session_record", "value": True, "length": 2})
    assert song.session_record and song.is_playing and out["unverified"] == ["session_record"]
    song.current_song_time = 3.0
    d.operations.tick()
    assert not song.session_record and not song.is_playing


@pytest.mark.parametrize("ending", ["late_tick", "disconnect"])
def test_a_recording_that_times_out_or_disconnects_still_stops(live, monkeypatch, ending):
    """The deadline is checked before the step, so a late tick used to mark the task unknown
    and leave recording on and the transport running; a script disconnect did the same."""
    song, _a, d, g = live
    song.current_song_time = 0.0
    out = d("record", {"generation": g, "action": "session_record", "value": True, "length": 2})
    assert song.session_record and song.is_playing
    if ending == "late_tick":
        clock = d.operations._clock() + 60.0  # Live's ticks stalled past the task deadline
        monkeypatch.setattr(d.operations, "_clock", lambda: clock)
        d.operations.tick()
    else:
        d.operations.invalidate()
    snap = d.operations.get(out["operation"]["operation"])
    assert snap["state"] == "unknown" and snap["may_have_applied"] is True, snap
    assert snap["reason"] == ("timeout" if ending == "late_tick" else "session_ended")
    assert snap["result"]["cleanup"]["ran"] is True
    assert not song.session_record and not song.is_playing


@pytest.mark.parametrize("playing", [False, True])
@pytest.mark.parametrize("ending", ["completed", "late_tick", "disconnect"])
def test_a_failed_recording_cleanup_is_unknown_and_keeps_the_guard(
    live, monkeypatch, playing, ending
):
    """N3 (round 6): a raising switch restore ended the task ready with session_record still on,
    and the guard (pending tasks only) let another recording start. F4 (round 5): it must also
    never skip stopping a transport this call started."""
    song, _a, d, g = live
    song.current_song_time, song.is_playing = 0.0, playing
    args = {"generation": g, "action": "session_record", "value": True, "length": 2}
    op = d("record", args)["operation"]["operation"]

    def refuse(self, value):
        raise RuntimeError("D:/Music/someone/private.als")

    stuck = property(lambda s: s.__dict__["session_record"], refuse)
    monkeypatch.setattr(type(song), "session_record", stuck, False)
    if ending == "completed":
        song.current_song_time = 3.0
        d.operations.tick()
    elif ending == "late_tick":
        clock = d.operations._clock() + 60.0  # Live's ticks stalled past the task deadline
        monkeypatch.setattr(d.operations, "_clock", lambda: clock)
        d.operations.tick()
    else:
        d.operations.invalidate()
    snap = d.operations.get(op)
    assert snap["state"] == "unknown" and snap["reason"] == "cleanup_failed", snap
    assert snap["applied"] is None and snap["may_have_applied"] is True
    result = snap["result"]
    if ending != "completed":
        report = result["cleanup"]
        assert report["ran"] is True and report["after"] == {
            "late_tick": "timeout", "disconnect": "session_ended"}[ending]  # fmt: skip
        result = report["result"]
    steps = [{"step": "session_record", "ok": False, "error": "RuntimeError",
              "observed": True, "restored": False}]  # fmt: skip
    if not playing:
        steps.append({"step": "stop_playing", "ok": True, "observed": False, "restored": True})
    assert result["status"] == "cleanup_failed" and result["cleanup"] == steps
    assert song.is_playing is playing and "private" not in repr(snap)
    if ending == "disconnect":
        return
    other = {**args, "action": "arrangement_record"}
    assert d("record", other)["code"] == "recording_active" and not song.record_mode
    song.__dict__["session_record"] = False  # turned off by hand; a readback now shows it
    assert d("record", other)["operation"]["state"] == "pending" and song.record_mode


def begin_recording(d, g, **params):
    args = {"action": "arrangement_record", "value": True, "length": 2, **params}
    return d("record", {"generation": g, **args})["operation"]["operation"]


def test_a_running_recording_keeps_its_controls_and_refuses_the_rest(live):
    """Only meter and cue tasks excluded transport writes, so a jump could move a recording."""
    song, _a, d, g = live
    song.history.append("edit")
    song.stop_all_clips = lambda: None
    op = begin_recording(d, g)
    (scene,) = refs(d, {"kind": "scene", "scene": 0})
    for method, params in (
        ("transport", {"action": "jump_to", "beats": 30}),
        ("transport", {"action": "play"}),
        ("set_session", {"tempo": 90.0}),
        ("undo", {}),
        ("set_cue_points", {"cues": [], "add": [{"time": 8}]}),
    ):
        assert d(method, {"generation": g, **params})["code"] == "transport_busy", method
    assert song.current_song_time == 0.0 and song.tempo == 120.0
    launched = d("launch", {"action": "fire", "targets": [{"kind": "scene", "ref": scene}]})
    assert launched["status"] == "complete"
    assert "code" not in d("transport", {"generation": g, "action": "stop_all_clips"})
    d.operations.tick()  # seen playing
    assert d("transport", {"generation": g, "action": "stop"})["is_playing"] is False
    d.operations.tick()  # a stopped recording ends at once
    assert d.operations.get(op)["state"] == "ready" and not song.record_mode
    assert d("transport", {"generation": g, "action": "play"})["is_playing"] is True


def test_a_recording_starts_at_the_playhead_not_at_the_launch_position(live, monkeypatch):
    song, _a, d, g = live
    song.current_song_time, song.start_time = 8.0, 40.0

    def start(self):
        self.current_song_time, self.is_playing = self.start_time, True

    monkeypatch.setattr(Song, "start_playing", start)
    op = begin_recording(d, g)
    assert not song.record_mode and not song.is_playing  # both positions are read back first
    d.operations.tick()
    assert song.record_mode and song.is_playing and song.current_song_time == 8.0
    d.operations.tick()
    song.current_song_time = 10.0
    d.operations.tick()
    snap = d.operations.get(op)
    assert snap["state"] == "ready" and snap["result"]["recorded_beats"] == 2.0, snap
    assert song.start_time == 40.0 and not song.record_mode and not song.is_playing


def test_a_recording_that_starts_elsewhere_ends_at_once(live, monkeypatch):
    song, _a, d, g = live
    song.current_song_time, song.start_time = 8.0, 40.0

    def start(self):
        self.current_song_time, self.is_playing = 40.0, True

    monkeypatch.setattr(Song, "start_playing", start)
    op = begin_recording(d, g)
    d.operations.tick()
    d.operations.tick()
    snap = d.operations.get(op)
    assert snap["state"] == "unknown" and snap["reason"] == "wrong_start", snap
    assert not song.record_mode and not song.is_playing and song.start_time == 40.0


@pytest.mark.parametrize("field", ["current_song_time", "start_time"])
def test_a_user_move_before_the_recording_starts_wins(live, monkeypatch, field):
    song, _a, d, g = live
    song.current_song_time, song.start_time = 8.0, 40.0
    op = begin_recording(d, g)
    setattr(song, field, 20.0)
    clock = d.operations._clock() + 1.5
    monkeypatch.setattr(d.operations, "_clock", lambda: clock)
    d.operations.tick()
    assert d.operations.get(op)["state"] == "failed"
    assert not song.record_mode and not song.is_playing and getattr(song, field) == 20.0


def loop_start(monkeypatch, song, first):
    """A looped Set (0..4) whose playback is first seen at beat ``first``."""
    song.loop, song.loop_start, song.loop_length = True, 0.0, 4.0

    def start(self):
        self.current_song_time, self.is_playing = first, True

    monkeypatch.setattr(Song, "start_playing", start)


def test_a_loop_that_overrides_a_start_at_its_end_is_a_wrong_start(live, monkeypatch):
    """Beat 0.1 passed as beat 4 wrapped, though playback from the loop end never wraps."""
    song, _a, d, g = live
    song.current_song_time = song.start_time = 4.0
    loop_start(monkeypatch, song, 0.1)
    op = begin_recording(d, g)
    d.operations.tick()
    snap = d.operations.get(op)
    assert snap["state"] == "unknown" and snap["reason"] == "wrong_start", snap
    assert not song.record_mode and not song.is_playing


@pytest.mark.parametrize("start", [3.9, 0.0])
def test_a_recording_that_wraps_or_starts_inside_the_loop_goes_on(live, monkeypatch, start):
    song, _a, d, g = live
    song.current_song_time = song.start_time = start
    loop_start(monkeypatch, song, 0.1)
    op = begin_recording(d, g)
    d.operations.tick()
    assert d.operations.get(op)["state"] == "pending"
    assert song.record_mode and song.is_playing


def lagging_launch(monkeypatch, song):
    """``start_time`` whose writes are dropped while ``hold`` is non-empty; and the writes made
    while the transport played or a record switch was on."""
    at, hold, bad = {"launch": song.start_time}, [], []

    def write(self, value):
        if self.is_playing or self.record_mode or self.session_record:
            bad.append(value)
        if not hold:
            at["launch"] = value

    prop = property(lambda _s: at["launch"], write)
    monkeypatch.setattr(Song, "start_time", prop, raising=False)
    return at, hold, bad


def take_controls(d, g):
    """Each take control once: its refusal code, None for one that ran."""
    (scene,) = refs(d, {"kind": "scene", "scene": 0})
    calls = (
        ("launch", {"action": "fire", "targets": [{"kind": "scene", "ref": scene}]}),
        ("transport", {"generation": g, "action": "stop_all_clips"}),
        ("record", {"generation": g, "action": "capture_midi"}),
        ("record", {"generation": g, "action": "capture_and_insert_scene"}),
    )
    return [d(method, params).get("code") for method, params in calls]


def test_take_controls_wait_for_the_recording_and_end_with_it(live, monkeypatch):
    """A pending record task let launches through before the launch position was read back
    and while it was on its way back."""
    song, _a, d, g = live
    song.current_song_time, song.start_time = 8.0, 40.0
    song.stop_all_clips = lambda: None
    captured = []
    song.can_capture_midi, song.capture_midi = True, captured.append
    song.capture_and_insert_scene = lambda: song.scenes.append(Scene("captured"))
    at, hold, _bad = lagging_launch(monkeypatch, song)
    hold.append("arming")
    op = begin_recording(d, g)
    d.operations.tick()  # the launch position is not at the playhead yet
    busy = ["transport_busy"] * 4
    assert take_controls(d, g) == busy and not captured and not song.record_mode
    assert len(song.scenes) == 2
    assert d("transport", {"generation": g, "action": "stop"})["code"] == "transport_busy"
    hold.clear()
    at["launch"] = 8.0
    d.operations.tick()
    assert song.record_mode and song.is_playing
    assert take_controls(d, g) == [None] * 4 and captured == [0] and len(song.scenes) == 3
    d.operations.tick()
    hold.append("returning")
    song.current_song_time = 10.0
    d.operations.tick()  # the recording is over; the launch position is not back
    assert d.operations.get(op)["state"] == "pending" and not song.record_mode
    assert take_controls(d, g) == busy and captured == [0] and len(song.scenes) == 3
    song.is_playing = True  # a running transport can always be stopped
    assert d("transport", {"generation": g, "action": "stop"})["is_playing"] is False
    hold.clear()
    d.operations.tick()
    assert d.operations.get(op)["state"] == "ready" and song.start_time == 40.0


@pytest.mark.parametrize("ending", ["tick", "disconnect"])
@pytest.mark.parametrize("phase", ["arm", "settle"])
def test_a_recording_leaves_the_launch_position_under_the_users_playback(
    live, monkeypatch, phase, ending
):
    """The launch position was written back while the user played or recorded."""
    song, _a, d, g = live
    song.current_song_time, song.start_time = 8.0, 40.0
    _at, hold, bad = lagging_launch(monkeypatch, song)
    op = begin_recording(d, g)
    if phase == "arm":
        song.is_playing = True
    else:
        d.operations.tick()
        d.operations.tick()
        hold.append("returning")
        song.current_song_time = 10.0
        d.operations.tick()
        hold.clear()
        song.session_record = True  # the user's own recording, during the return
    if ending == "tick":
        d.operations.tick()
        result = d.operations.get(op)["result"]
    else:
        d.operations.invalidate()
        result = d.operations.get(op)["result"]["cleanup"]["result"]
    assert bad == [] and song.start_time == 8.0, result
    assert result["launch_position"]["state"] == "left_to_user", result
    assert result.get("status") != "cleanup_failed"
    assert song.is_playing is (phase == "arm") and song.session_record is (phase == "settle")


@pytest.mark.parametrize("kind", ["meter_range", "cue_points"])
def test_capture_scene_waits_for_a_meter_or_cue_task(live, kind):
    """capture_and_insert_scene relaunches what plays; it ran under a metering or cue task."""
    song, _a, d, g = live
    song.capture_and_insert_scene = lambda: song.scenes.append(Scene("captured"))
    done = []
    d.operations.start_task(kind, lambda: {"done": True} if done else None, timeout=5.0)
    args = {"generation": g, "action": "capture_and_insert_scene"}
    assert d("record", args)["code"] == "transport_busy" and len(song.scenes) == 2
    done.append(True)
    d.operations.tick()
    assert d("record", args)["scenes_added"] == 1


@pytest.mark.parametrize("switch", ["session_record", "arrangement_overdub"])
def test_another_record_switch_changed_before_the_recording_starts_wins(live, monkeypatch, switch):
    """Only the requested switch was compared while the launch position was read back, so a
    recording began on top of a switch the user had just changed."""
    song, _a, d, g = live
    song.current_song_time, song.start_time = 8.0, 40.0
    song.arrangement_overdub = True
    _at, hold, bad = lagging_launch(monkeypatch, song)
    hold.append("arming")
    op = begin_recording(d, g)
    d.operations.tick()  # still waiting for the launch position
    hold.clear()
    song.start_time = 8.0
    setattr(song, switch, not getattr(song, switch))  # the user's
    d.operations.tick()
    snap = d.operations.get(op)
    assert snap["state"] == "failed" and snap["result"]["rejected"]["code"] == "transport_changed"
    assert not song.record_mode and not song.is_playing and bad == []
    assert song.session_record is (switch == "session_record")
    assert song.arrangement_overdub is (switch == "session_record")
    # A switch the user turned on keeps the launch position; one turned off records nothing.
    state, launch = ("left_to_user", 8.0) if switch == "session_record" else ("restored", 40.0)
    assert snap["result"]["launch_position"]["state"] == state and song.start_time == launch


@pytest.mark.parametrize("lands", [True, False])
def test_switch_release_can_lag_behind_transport_stop(live, monkeypatch, lands):
    song, _, d, g = live
    writes = []
    state = [False]

    def write(_, value):
        writes.append(value)
        if value:
            state[0] = True

    monkeypatch.setattr(Song, "record_mode", property(lambda _: state[0], write), raising=False)
    op = record_to_the_stop(d, g, song, moved=True)
    assert d.operations.get(op)["state"] == "pending"
    assert not song.is_playing and song.start_time == 8.0
    if lands:
        state[0] = False
    else:
        clock = d.operations._clock() + 1.5
        monkeypatch.setattr(d.operations, "_clock", lambda: clock)
    d.operations.tick()
    snap = d.operations.get(op)
    assert writes == [True, False]
    assert snap["result"]["cleanup"][0]["restored"] is lands
    if lands:
        assert snap["state"] == "ready" and song.start_time == 40.0
        assert snap["result"]["restored"]["record_mode"] is False
    else:
        assert snap["reason"] == "cleanup_failed" and song.start_time == 8.0
        assert snap["result"]["launch_position"]["state"] == "not_restored"


def delayed_stop(monkeypatch, song):
    """``stop_playing`` that does not show until ``land()``; the stops sent, and ``land``."""
    sent = []
    monkeypatch.setattr(Song, "stop_playing", lambda self: sent.append(self.current_song_time))

    def land():
        song.is_playing = False

    return sent, land


def record_to_the_stop(d, g, song, moved):
    """A bounded recording up to its cleanup tick; with ``moved``, from a moved launch
    position."""
    song.current_song_time = 8.0
    song.start_time = 40.0 if moved else 8.0
    op = begin_recording(d, g)
    if moved:
        d.operations.tick()  # armed
    d.operations.tick()  # seen playing
    song.current_song_time = 10.0
    d.operations.tick()  # the cleanup: switch off, stop sent
    return op


@pytest.mark.parametrize("moved", [False, True])
def test_a_stop_that_shows_a_tick_later_is_waited_for(live, monkeypatch, moved):
    """Playback still read as running right after stop_playing: the task ended cleanup_failed
    and the launch position was reported left_to_user."""
    song, _a, d, g = live
    song.start_time = 8.0
    _at, _hold, bad = lagging_launch(monkeypatch, song)
    sent, land = delayed_stop(monkeypatch, song)
    op = record_to_the_stop(d, g, song, moved)
    snap = d.operations.get(op)
    assert snap["state"] == "pending" and not song.record_mode and sent == [10.0], snap
    other = {"generation": g, "action": "session_record", "value": True, "length": 2}
    assert d("record", other)["code"] == "recording_active"
    song.current_song_time = 10.25  # where the transport came to rest
    land()
    d.operations.tick()
    snap = d.operations.get(op)
    result = snap["result"]
    assert snap["state"] == "ready" and "status" not in result, snap
    assert result["cleanup"][-1] == {
        "step": "stop_playing", "ok": True, "observed": False, "restored": True}  # fmt: skip
    assert result["restored"] == {"record_mode": False, "is_playing": False}
    assert result["recorded_beats"] == 2.25 and sent == [10.0] and bad == []
    if moved:
        assert result["launch_position"]["state"] == "restored" and song.start_time == 40.0
    else:
        assert "launch_position" not in result


@pytest.mark.parametrize("ending", ["deadline", "late_tick", "disconnect"])
@pytest.mark.parametrize("moved", [False, True])
def test_a_stop_that_never_shows_fails_safe(live, monkeypatch, moved, ending):
    song, _a, d, g = live
    song.start_time = 8.0
    _at, _hold, bad = lagging_launch(monkeypatch, song)
    sent, _land = delayed_stop(monkeypatch, song)
    op = record_to_the_stop(d, g, song, moved)
    if ending == "disconnect":
        d.operations.invalidate()
    else:
        clock = d.operations._clock() + (1.5 if ending == "deadline" else 60.0)
        monkeypatch.setattr(d.operations, "_clock", lambda: clock)
        d.operations.tick()
    snap = d.operations.get(op)
    assert snap["state"] == "unknown" and snap["reason"] == "cleanup_failed", snap
    result = snap["result"] if ending == "deadline" else snap["result"]["cleanup"]["result"]
    assert result["status"] == "cleanup_failed"
    assert result["cleanup"][-1] == {
        "step": "stop_playing", "ok": True, "observed": True, "restored": False}  # fmt: skip
    assert sent == [10.0] and bad == [] and song.is_playing and not song.record_mode
    if moved:  # ours, not the user's: never reported as left to them, never written while playing
        assert result["launch_position"]["state"] == "not_restored" and song.start_time == 8.0
    if ending != "disconnect":
        other = {"generation": g, "action": "session_record", "value": True, "length": 2}
        assert d("record", other)["code"] == "recording_active" and not song.session_record


def test_a_wrong_start_survives_a_delayed_stop(live, monkeypatch):
    song, _a, d, g = live
    song.current_song_time, song.start_time = 8.0, 40.0

    def start(self):
        self.current_song_time, self.is_playing = 40.0, True

    monkeypatch.setattr(Song, "start_playing", start)
    sent, land = delayed_stop(monkeypatch, song)
    op = begin_recording(d, g)
    d.operations.tick()
    d.operations.tick()
    assert d.operations.get(op)["state"] == "pending" and sent == [40.0]
    land()
    d.operations.tick()
    snap = d.operations.get(op)
    assert snap["state"] == "unknown" and snap["reason"] == "wrong_start", snap
    assert snap["result"]["rejected"]["code"] == "wrong_start" and sent == [40.0]
    assert snap["result"]["launch_position"]["state"] == "restored"
    assert not song.record_mode and not song.is_playing and song.start_time == 40.0


@pytest.mark.parametrize("takeover", ["session_record", "is_playing"])
def test_a_takeover_after_a_delayed_stop_keeps_the_launch_position(live, monkeypatch, takeover):
    """Once the stop has been read back, playback or a record switch is the user's again."""
    song, _a, d, g = live
    song.start_time = 8.0
    _at, hold, bad = lagging_launch(monkeypatch, song)
    sent, land = delayed_stop(monkeypatch, song)
    op = record_to_the_stop(d, g, song, moved=True)
    land()
    if takeover == "session_record":
        song.session_record = True  # before the stop was read back
    else:
        hold.append("returning")
        d.operations.tick()  # the stop is read back; the launch position is not back yet
        assert d.operations.get(op)["state"] == "pending"
        hold.clear()
        song.is_playing = True
    d.operations.tick()
    snap = d.operations.get(op)
    assert snap["state"] == "ready" and "status" not in snap["result"], snap
    assert snap["result"]["launch_position"]["state"] == "left_to_user"
    assert snap["result"]["cleanup"][-1]["restored"] is True
    assert sent == [10.0] and bad == [] and song.start_time == 8.0
    assert getattr(song, takeover) is True


def test_trigger_session_record_is_not_exposed(live):
    """F3 (round 5): trigger_session_record ran unbounded, outside the operation and guard."""
    song, _a, d, g = live
    with pytest.raises(ValueError, match="'action' must be one of"):
        d("record", {"generation": g, "action": "trigger_session_record", "length": 4})
    assert not song.session_record and not song.is_playing
    assert "trigger_session_record" not in get_args(RecordAction)


def test_a_second_bounded_recording_is_refused_while_one_runs(live):
    """R8: an overlap would snapshot the first one's switch as "before" and leave it on."""
    song, _a, d, g = live
    song.current_song_time = 0.0
    first = {"generation": g, "action": "arrangement_record", "value": True, "length": 2}
    d("record", first)
    out = d("record", {**first, "action": "session_record"})
    assert out["code"] == "recording_active" and not song.session_record
    song.current_song_time = 3.0
    d.operations.tick()
    assert not song.record_mode and not song.is_playing
    assert d("record", {**first, "action": "session_record"})["operation"]["state"] == "pending"


def test_view_show_select_and_audition(live):
    song, app, d, g = live
    out = d("view", {"generation": g, "action": "show", "view": "Browser"})
    assert out["visible"]["Browser"] is True
    (ref,) = refs(d, {"kind": "scene", "scene": 1})
    out = d("select", {"targets": [{"kind": "scene", "ref": ref}]})
    assert out["selected"] and song.view.selected_scene is song.scenes[1]
    d("view", {"generation": g, "action": "audition", "root": "samples", "path": ["Kick.wav"]})
    assert app.browser.previewed.name == "Kick.wav"
    out = d("view", {"generation": g, "action": "zoom", "view": "Arranger", "direction": "up"})
    assert out["code"] == "unsupported"  # the fake has no zoom_view


# ---- host facades --------------------------------------------------------------------------


def test_live_delete_routes_children_first_and_needs_expect_name(monkeypatch):
    from abletonlivemcp.models_control import StructTarget
    from abletonlivemcp.tools import tracks as tools

    calls = []

    def fake_call(method, params=None):
        calls.append((method, params))
        if method == "ref_issue":
            return {"refs": [{"kind": t["kind"], "ref": f"r{i}", "name": "n"}
                             for i, t in enumerate(params["targets"])]}  # fmt: skip
        return {"status": "complete"}

    monkeypatch.setattr("abletonlivemcp.server._call", fake_call)
    monkeypatch.setattr(tools, "_call", fake_call)
    targets = [
        StructTarget(kind="track", track=0, expect_name="n"),
        StructTarget(kind="scene", scene=1, expect_name="n"),
    ]
    with pytest.raises(ValueError):
        tools.live_delete.__wrapped__([StructTarget(kind="scene", scene=0)])
    tools.live_delete.__wrapped__(targets)
    assert [m for m, _ in calls if m != "ref_issue"] == ["delete_scenes", "delete_tracks"]
    with pytest.raises(ValueError, match="device"):  # server.Refusal("unsupported", ...)
        tools.live_duplicate.__wrapped__([StructTarget(kind="device", track=0, path=[0])])
