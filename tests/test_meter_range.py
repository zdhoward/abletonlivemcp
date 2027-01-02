"""``meter_range`` through the real bridge gate, on a fake transport with a fake clock."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError, validate_call

from abletonlivemcp.errors import Invalid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "remote_script"))

from AbletonLiveMCP import dom_meter  # noqa: E402
from AbletonLiveMCP.handlers import make_dispatch  # noqa: E402
from AbletonLiveMCP.safety import Safety  # noqa: E402

MARKER = 417.0  # where Live's own launch position sits: a seek leaves it behind


class Track:
    def __init__(self, name, gain):
        self.name, self.gain, self.song = name, gain, None
        self.has_audio_output = True

    @property
    def output_meter_left(self):
        return self.gain if self.song.is_playing else 0.0

    @property
    def output_meter_right(self):
        return self.output_meter_left / 2


class Song:
    def __init__(self):
        self.tempo, self.is_playing, self.current_song_time = 120.0, False, 8.0
        self.signature_numerator = self.signature_denominator = 4
        self.loop, self.loop_start, self.loop_length = False, 0.0, 16.0
        self.song_length = 600.0
        self.record_mode = self.session_record = self.arrangement_overdub = False
        self.tracks = [Track("Kick", 0.5), Track("Bass", 0.7)]
        self.return_tracks = [Track("Rev", 0.1)]
        self.master_track = Track("Main", 0.9)
        for t in [*self.tracks, *self.return_tracks, self.master_track]:
            t.song = self
        self.scenes, self.cue_points = [], []
        self.start_time = MARKER
        self.resume_at = None  # a Live that starts here whatever its launch position reads

    def start_playing(self):
        at = self.start_time if self.resume_at is None else self.resume_at
        self.current_song_time, self.is_playing = at, True

    def continue_playing(self):  # Live 12.4.17: a seek does not move where this resumes
        self.current_song_time = getattr(self, "start_time", self.current_song_time)
        self.is_playing = True

    def stop_playing(self):
        self.is_playing = False

    def advance(self, seconds):
        if not self.is_playing:
            return
        self.current_song_time += seconds * self.tempo / 60.0
        end = self.loop_start + self.loop_length
        if self.loop and end <= self.current_song_time < end + 1:
            self.current_song_time -= self.loop_length


class Rig:
    def __init__(self):
        self.song, self.now, self.read_only = Song(), 1000.0, False
        safety = Safety(lambda: self.song, policy=lambda: self.read_only)
        self.d = make_dispatch(lambda: self.song, SimpleNamespace(), safety)
        self.d.operations._clock = lambda: self.now
        self.gen = self.d("session_info", {})["generation"]

    def call(self, **params):
        return self.d("meter_range", {"generation": self.gen, "start": 100, "end": 104, **params})

    def begin(self, **params):
        self.op = self.call(**params)["operation"]["operation"]

    def tick(self, seconds=0.1):
        self.now += seconds
        self.song.advance(seconds)
        self.d.operations.tick()
        return self.snap()

    def snap(self):
        return self.d.operations.get(self.op)

    def until(self, test, limit=1000):
        for _ in range(limit):
            if test(self.tick()):
                return self.snap()
        raise AssertionError(self.snap())

    def run(self):
        return self.until(lambda s: s["state"] != "pending")

    def sampling(self, past=101.0):
        self.until(lambda _s: self.song.is_playing and self.song.current_song_time > past)


@pytest.fixture
def rig():
    return Rig()


def rejected(snap, code):
    assert snap["result"]["rejected"]["code"] == code, snap
    assert "measurement" not in snap["result"]
    return snap


def test_measures_the_requested_beats_on_every_track_and_restores(rig):
    rig.begin(tracks=[0, 1, "return:0"], timeline=True)
    assert not rig.song.is_playing and rig.song.current_song_time == 8.0  # nothing blocks the call
    snap = rig.run()
    assert snap["state"] == "ready", snap
    data = snap["result"]["measurement"]
    assert data["units"] == "live_meter_normalized_0_to_1" and data["is_db"] is False
    assert [t["track"] for t in data["tracks"]] == [0, 1, "return:0", "master"]
    assert [t["peak"] for t in data["tracks"]] == [0.5, 0.7, 0.1, 0.9]
    assert [t["peak_db_approx"] for t in data["tracks"]] == [-32.0, -16.8, -62.4, -1.6]
    assert 100 <= data["first_beat"] < data["last_beat"] < 104 and data["sample_count"] >= 15
    assert data["beats"] == sorted(data["beats"])
    for row in data["tracks"]:
        assert len(row["left"]) == len(row["right"]) == len(data["beats"])
    assert not rig.song.is_playing and rig.song.current_song_time == 8.0
    assert snap["result"]["restored"]["transport"] == "restored"


def test_play_that_resumes_at_417_instead_of_100_is_rejected(rig):
    """The session bug: a seek to 100 resumed near 417 and the meters read there were used."""
    rig.song.resume_at = MARKER
    rig.begin()
    snap = rejected(rig.run(), "wrong_start")
    assert snap["state"] == "failed" and snap["applied"] is False
    assert not rig.song.is_playing and rig.song.current_song_time == 8.0


def test_a_seek_live_ignores_is_rejected_without_playing(rig, monkeypatch):
    stuck = property(lambda s: 8.0, lambda s, v: None)
    monkeypatch.setattr(Song, "current_song_time", stuck, raising=False)
    monkeypatch.setattr(Song, "start_playing", lambda s: pytest.fail("played"))
    rig.begin()
    rejected(rig.run(), "wrong_seek")


@pytest.mark.parametrize(
    "params",
    [
        {"start": 104, "end": 100},
        {"start": 598, "end": 604},  # past the song end
        {"start": 100, "end": 200},  # 50 s
        {"start": 100, "end": 100.5},  # 0.25 s cannot give 5 samples
        {"start": -1},
        {"end": float("nan")},
        {"min_samples": 1},
        {"tracks": [0, 0]},
        {"tracks": [9]},
    ],
)
def test_bad_requests_are_refused_before_any_change(rig, params):
    with pytest.raises(ValueError):
        rig.call(**params)
    assert not rig.song.is_playing and rig.song.current_song_time == 8.0


def test_a_track_without_audio_output_is_skipped_and_named(rig):
    rig.song.tracks[1].has_audio_output = False
    out = rig.call(tracks=[1, 0])
    assert out["tracks"] == [0, "master"]
    assert out["skipped"] == [{"track": 1, "reason": "no audio output"}]


def test_sections_are_measured_in_turn_without_a_timeline(rig):
    rig.begin(start=None, end=None, sections=[{"start": 100, "end": 104}, {"start": 40, "end": 44}])
    snap = rig.run()
    assert snap["state"] == "ready", snap
    rows = snap["result"]["measurements"]
    assert [(r["start"], r["end"]) for r in rows] == [(100, 104), (40, 44)]
    assert all(r["tracks"][-1]["peak"] == 0.9 and "left" not in r["tracks"][-1] for r in rows)
    assert not rig.song.is_playing and rig.song.current_song_time == 8.0


def test_a_section_the_user_interrupts_ends_the_series_and_keeps_the_earlier_ones(rig):
    rig.begin(start=None, end=None, sections=[{"start": 100, "end": 104}, {"start": 40, "end": 60}])
    rig.until(lambda _s: rig.song.is_playing and 41 < rig.song.current_song_time < 60)
    rig.song.is_playing = False
    snap = rig.run()
    assert snap["state"] == "failed" and snap["result"]["failed_section"] == 1, snap
    assert snap["result"]["rejected"]["code"] == "transport_stopped"
    assert [r["start"] for r in snap["result"]["measurements"]] == [100]


def test_sections_are_all_checked_before_anything_plays(rig):
    for sections in ([], [{"start": 0, "end": 4}, {"start": 9, "end": 8}],
                     [{"start": 0, "end": 58}] * 5):
        with pytest.raises(ValueError):
            rig.call(start=None, end=None, sections=sections)
    assert not rig.song.is_playing and rig.song.current_song_time == 8.0


@pytest.mark.parametrize("switch", dom_meter.RECORD_SWITCHES)
def test_never_plays_while_a_record_switch_is_on(rig, switch):
    setattr(rig.song, switch, True)
    assert rig.call()["code"] == "recording_active" and not rig.song.is_playing


def test_session_override_refuses_before_or_during_playback(rig):
    rig.song.back_to_arranger = True
    assert rig.call()["code"] == "arrangement_overridden"
    rig.song.back_to_arranger = False
    rig.begin()
    rig.sampling()
    rig.song.back_to_arranger = True
    rejected(rig.run(), "arrangement_overridden")
    assert rig.song.back_to_arranger


def test_user_seek_during_restore_wins(rig):
    rig.begin()
    rig.sampling()
    rig.until(lambda _: not rig.song.is_playing)
    rig.song.current_song_time = 50
    assert rig.run()["result"]["restored"]["playhead"]["state"] == "left_to_user"
    assert rig.song.current_song_time == 50


def test_busy_transport_is_refused(rig):
    rig.begin()
    assert rig.call()["code"] == "transport_busy"
    rig.run()
    rig.song.is_playing = True
    assert rig.call()["code"] == "transport_playing" and rig.song.is_playing


def test_a_recording_started_midway_is_never_stopped(rig):
    rig.begin()
    rig.sampling()
    rig.song.record_mode = True
    rejected(rig.run(), "recording_started")
    assert rig.song.is_playing and rig.song.record_mode


def test_user_stop_and_user_jump_reject_and_keep_the_users_playhead(rig):
    rig.begin()
    rig.sampling()
    rig.song.is_playing = False
    at = rig.song.current_song_time
    rejected(rig.run(), "transport_stopped")
    assert rig.song.current_song_time == at and not rig.song.is_playing

    rig.begin()
    rig.sampling()
    rig.song.current_song_time = 300.0
    rejected(rig.run(), "position_jump")
    assert not rig.song.is_playing and rig.song.current_song_time >= 300.0


def test_a_loop_inside_the_range_is_off_while_measuring_and_back_after(rig):
    rig.song.loop, rig.song.loop_start, rig.song.loop_length = True, 96.0, 6.0
    rig.begin()
    rig.sampling()
    assert rig.song.loop is False
    snap = rig.run()
    assert snap["state"] == "ready" and rig.song.loop is True, snap
    assert snap["result"]["restored"]["loop"] == "restored"


def test_an_unrelated_loop_is_untouched_and_a_changed_one_rejects(rig):
    rig.song.loop = True  # beats 0..16
    rig.begin()
    rig.sampling()
    assert rig.song.loop is True
    rig.song.loop = False  # the user's change stays
    rejected(rig.run(), "loop_changed")
    assert rig.song.loop is False


def test_too_few_samples_and_gaps_are_rejected(rig):
    rig.begin(end=108, min_samples=30)
    rig.sampling()
    for _ in range(12):
        rig.tick(0.3)
    rejected(rig.run(), "too_few_samples")

    rig.begin(end=110)
    rig.sampling()
    rig.tick(1.6)  # Live stalled
    rejected(rig.run(), "incomplete_coverage")


def test_playback_that_never_starts_or_never_arrives_times_out(rig, monkeypatch):
    monkeypatch.setattr(Song, "start_playing", lambda s: None)
    rig.begin()
    rejected(rig.run(), "not_started")
    assert rig.song.current_song_time == 8.0
    monkeypatch.undo()

    rig.begin()
    rig.sampling()
    rig.song.advance = lambda _s: None
    rejected(rig.run(), "timeout")
    assert not rig.song.is_playing and rig.song.current_song_time == 8.0


@pytest.mark.parametrize("ending", ["stalled_ticks", "disconnect"])
def test_a_lost_task_still_restores(rig, ending):
    rig.song.loop, rig.song.loop_start, rig.song.loop_length = True, 96.0, 6.0
    rig.begin()
    rig.sampling()
    if ending == "disconnect":
        rig.d.operations.invalidate()
    else:
        rig.now += 120
        rig.d.operations.tick()
    snap = rig.snap()
    assert snap["state"] == "unknown" and snap["result"]["cleanup"]["ran"] is True, snap
    assert not rig.song.is_playing and rig.song.loop and rig.song.current_song_time == 8.0


def test_a_transport_that_will_not_stop_is_not_reported_as_ready(rig, monkeypatch):
    monkeypatch.setattr(Song, "stop_playing", lambda s: None)
    rig.begin()
    snap = rig.run()
    assert snap["state"] == "unknown" and snap["reason"] == "cleanup_failed"
    assert snap["result"]["restored"]["transport"] == "not_restored"


def test_an_unreadable_meter_rejects_and_restores(rig):
    rig.begin(tracks=[0])
    rig.sampling()
    rig.song.tracks[0].gain = "private text"
    snap = rejected(rig.run(), "read_failed")
    assert "private" not in json.dumps(snap)
    assert not rig.song.is_playing and rig.song.current_song_time == 8.0


def test_read_only_turned_on_before_the_seek_moves_nothing(rig):
    rig.begin()
    rig.read_only = True
    rejected(rig.run(), "refused:read_only")
    assert not rig.song.is_playing and rig.song.current_song_time == 8.0


def test_a_long_range_outlives_the_short_task_cap_and_stays_bounded(rig):
    """29 s of playback: the registry capped every task at 10 s."""
    rig.begin(end=158, tracks=[0, 1], timeline=True)
    snap = rig.run()
    assert snap["state"] == "ready", snap
    data = snap["result"]["measurement"]
    assert data["sample_count"] > 250 and len(data["beats"]) <= dom_meter.MAX_POINTS
    assert data["tracks"][-1]["peak"] == 0.9


def late_stop(monkeypatch, ticks=1):
    """A Live that plays on for ``ticks`` more ticks after stop_playing."""
    left, advance = [], Song.advance

    def stop(self):
        if not left:
            left.append(ticks)

    def run_on(self, seconds):
        advance(self, seconds)
        if left:
            left[0] -= 1
            if left[0] <= 0:
                left.clear()
                self.is_playing = False

    monkeypatch.setattr(Song, "stop_playing", stop)
    monkeypatch.setattr(Song, "advance", run_on)


@pytest.mark.parametrize("ticks", [1, 3])
def test_a_late_stop_is_not_taken_for_a_user_move(rig, monkeypatch, ticks):
    late_stop(monkeypatch, ticks)
    rig.begin()
    snap = rig.run()
    assert snap["state"] == "ready", snap
    assert snap["result"]["restored"]["playhead"]["state"] == "restored"
    assert not rig.song.is_playing and rig.song.current_song_time == 8.0


def test_a_playhead_that_moves_once_more_after_the_stop_reads_true_is_restored(rig, monkeypatch):
    def stop(self):
        self.is_playing, self.advance = False, last_tick

    def last_tick(seconds):
        rig.song.current_song_time += seconds * 2
        del rig.song.advance

    monkeypatch.setattr(Song, "stop_playing", stop)
    rig.begin()
    snap = rig.run()
    assert snap["result"]["restored"]["playhead"]["state"] == "restored", snap
    assert rig.song.current_song_time == 8.0


def test_a_late_stop_that_wraps_at_the_restored_loop_is_restored(rig, monkeypatch):
    late_stop(monkeypatch, 3)
    rig.song.loop, rig.song.loop_start, rig.song.loop_length = True, 96.0, 8.4
    rig.begin()
    snap = rig.run()
    assert snap["state"] == "ready" and rig.song.current_song_time == 8.0, snap


@pytest.mark.parametrize("to", [50.0, 300.0])
def test_a_user_seek_while_the_stop_is_pending_wins(rig, monkeypatch, to):
    late_stop(monkeypatch, 3)
    rig.begin()
    rig.until(lambda _s: rig.song.current_song_time >= 104)
    rig.song.current_song_time = to
    snap = rig.run()
    assert snap["result"]["restored"]["playhead"]["state"] == "left_to_user"
    assert not rig.song.is_playing and abs(rig.song.current_song_time - to) < 1


def stall(rig):
    rig.now += 120
    rig.d.operations.tick()
    return rig.snap()


def refuse_playhead(monkeypatch, song):
    """Live refuses every playhead write from now on."""
    at = [song.__dict__.pop("current_song_time")]

    def write(self, value):
        raise RuntimeError("D:/Music/someone/private.als")

    monkeypatch.setattr(Song, "current_song_time", property(lambda s: at[0], write), raising=False)
    monkeypatch.setattr(Song, "advance", lambda s, seconds: None)
    return at


@pytest.mark.parametrize("fails", [False, True])
def test_finalizer_does_not_seek_before_stop_is_confirmed(rig, monkeypatch, fails):
    def stop():
        if fails:
            raise RuntimeError("stop refused")

    rig.begin()
    rig.sampling()
    song = rig.song
    monkeypatch.setattr(song, "stop_playing", stop)
    before = song.start_time, song.current_song_time
    snap = stall(rig)
    assert song.is_playing and (song.start_time, song.current_song_time) == before
    assert snap["reason"] == "cleanup_failed"
    assert rig.call()["code"] == "transport_busy"


def test_the_finalizer_reports_a_refused_playhead_and_holds_until_it_is_moved(rig, monkeypatch):
    rig.begin()
    rig.sampling()
    at = refuse_playhead(monkeypatch, rig.song)
    snap = stall(rig)
    assert snap["reason"] == "cleanup_failed" and "private" not in json.dumps(snap), snap
    result = snap["result"]["cleanup"]["result"]
    assert result["restored"]["playhead"]["state"] == "not_restored"
    assert result["cleanup_errors"] == [{"step": "playhead", "error": "RuntimeError"}]
    assert rig.call()["code"] == rig.call()["code"] == "transport_busy"
    at[0] = 60.0  # the user puts it somewhere
    assert rig.call()["operation"]["state"] == "pending"


def test_a_playhead_the_finalizer_cannot_see_back_is_not_called_restored(rig, monkeypatch):
    rig.begin()
    rig.sampling()
    at = [rig.song.__dict__.pop("current_song_time")]
    lagging = property(lambda s: at[0], lambda s, v: None)
    monkeypatch.setattr(Song, "current_song_time", lagging, raising=False)
    snap = stall(rig)
    assert snap["reason"] == "cleanup_failed", snap
    assert snap["result"]["cleanup"]["result"]["restored"]["playhead"]["state"] == "unobserved"
    assert rig.call()["code"] == "transport_busy"
    at[0] = 8.0  # it lands on a later tick
    assert rig.call()["operation"]["state"] == "pending"


def test_the_finalizer_keeps_a_user_stop_and_a_user_seek(rig):
    rig.begin()
    rig.sampling()
    rig.song.is_playing, rig.song.current_song_time = False, 50.0
    snap = stall(rig)
    playhead = snap["result"]["cleanup"]["result"]["restored"]["playhead"]
    assert playhead["state"] == "left_to_user" and rig.song.current_song_time == 50.0


def test_a_transport_that_did_not_stop_stays_reserved_until_it_is_back(rig, monkeypatch):
    monkeypatch.setattr(Song, "stop_playing", lambda s: None)
    rig.begin()
    assert rig.run()["reason"] == "cleanup_failed"
    monkeypatch.undo()
    write = {"generation": rig.gen}
    assert rig.d("transport", {**write, "action": "play"})["code"] == "transport_busy"
    assert rig.d("transport", {**write, "action": "stop"})["is_playing"] is False  # the way back
    assert rig.d("transport", {**write, "action": "play"})["code"] == "transport_busy"
    rig.song.current_song_time = 8.0
    assert rig.d("transport", {**write, "action": "play"})["is_playing"] is True


def test_a_loop_that_did_not_come_back_stays_reserved_until_it_is_on(rig, monkeypatch):
    rig.song.loop, rig.song.loop_start, rig.song.loop_length = True, 96.0, 6.0
    rig.begin()
    rig.sampling()
    rig.song.__dict__.pop("loop")
    on = [False]
    monkeypatch.setattr(Song, "loop", property(lambda s: on[0], lambda s, v: None), raising=False)
    snap = rig.run()
    assert snap["reason"] == "cleanup_failed", snap
    assert snap["result"]["restored"]["loop"] == "not_restored"
    write = {"generation": rig.gen}
    assert rig.d("set_session", {**write, "tempo": 90.0})["code"] == "transport_busy"
    assert "code" not in rig.d("set_session", {**write, "loop": {"on": True}})  # the way back
    on[0] = True
    assert rig.d("set_session", {**write, "tempo": 90.0})["mismatched"] == []


@pytest.mark.parametrize(
    ("method", "params"),
    [
        *[("transport", {"action": a}) for a in ("play", "stop", "continue", "stop_all_clips")],
        ("transport", {"action": "jump_to", "beats": 4}),
        ("play", {}),
        ("stop", {}),
        ("set_tempo", {"bpm": 90}),
        ("set_session", {"tempo": 90.0}),
        ("set_session", {"loop": {"on": True}}),
        ("undo", {}),
        ("launch", {"action": "fire"}),
        ("launch", {"action": "stop"}),
        ("fire_scene", {}),
    ],
)
def test_conflicting_writes_are_refused_while_measuring(rig, monkeypatch, method, params):
    fired = []
    scene = SimpleNamespace(name="A", is_triggered=False, fire=lambda: fired.append(1))
    slot = SimpleNamespace(name="S", has_clip=False, clip=None, fire=scene.fire, stop=scene.fire)
    rig.song.scenes, rig.song.tracks[0].clip_slots = [scene], [slot]
    rig.song.can_undo, rig.song.can_redo = True, False
    rig.song.undo = lambda: fired.append(1)
    rig.song.stop_all_clips = lambda: fired.append(1)
    issue = rig.d.safety.issue
    if method == "launch":
        track = rig.song.tracks[0]
        chain = (("track", track, {}), ("slot", slot, {"index": 0, "scene": scene}))
        params = {**params, "targets": [{"kind": "slot", "ref": issue(*chain)}]}
    elif method == "fire_scene":
        params = {"scene": issue(("scene", scene, {}))}
    rig.begin()
    rig.sampling()
    out = rig.d(method, {"generation": rig.gen, **params})
    assert out["code"] == "transport_busy", out
    assert not fired and rig.song.tempo == 120.0 and rig.song.loop is False
    assert rig.run()["state"] == "ready"
    assert rig.d(method, {"generation": rig.gen, **params}).get("code") != "transport_busy"


def test_session_fields_that_leave_playback_alone_still_write_while_measuring(rig):
    rig.song.metronome = False
    rig.begin()
    rig.sampling()
    out = rig.d("set_session", {"generation": rig.gen, "metronome": True})
    assert out["mismatched"] == [] and rig.song.metronome is True
    assert rig.run()["state"] == "ready"


def host_tool(monkeypatch, tempo=120.0):
    """``live_meter_range`` as a client reaches it, arguments validated, with the calls it sends."""
    from abletonlivemcp.tools import session

    sent = []

    def call(method, params=None):
        sent.append((method, params))
        return {"generation": 7, "tempo": tempo} if method == "session_info" else {}

    monkeypatch.setattr(session, "_call", call)
    return validate_call(session.live_meter_range.__wrapped__), sent


def test_host_tool_sends_the_range_and_generation(monkeypatch):
    meter, sent = host_tool(monkeypatch)
    meter(100, 104, [0, "master"])
    assert sent == [
        ("session_info", None),
        (
            "meter_range",
            {"start": 100, "end": 104, "tracks": [0], "min_samples": 5, "generation": 7},
        ),
    ]


def test_host_limits_match_the_bridge():
    from abletonlivemcp.tools import session

    assert session.MAX_METER_TRACKS + 1 == dom_meter.MAX_TRACKS
    assert session.MAX_METER_SECONDS == dom_meter.MAX_SECONDS
    assert session.MAX_METER_SECTIONS == dom_meter.MAX_SECTIONS


def test_host_takes_a_range_or_sections(monkeypatch):
    meter, sent = host_tool(monkeypatch)
    meter(sections=[[0, 4], [8, 12]], timeline=True)
    assert sent[-1][1] == {
        "sections": [{"start": 0, "end": 4}, {"start": 8, "end": 12}],
        "tracks": [], "min_samples": 5, "timeline": True, "generation": 7,
    }  # fmt: skip
    for bad in ({}, {"start": 1}, {"start": 0, "end": 4, "sections": [[0, 4]]}):
        with pytest.raises(Invalid, match="start and end, or sections"):
            meter(**bad)


def test_host_refuses_a_sixteenth_track_before_calling_live(monkeypatch):
    meter, sent = host_tool(monkeypatch)
    with pytest.raises(ValidationError, match="at most 15 items"):
        meter(100, 104, list(range(16)))
    assert sent == []
    meter(100, 104, [*range(15), "master"])  # Main does not use up a place
    assert sent[-1][1]["tracks"] == list(range(15))


def test_host_refuses_a_long_range_without_sending_it(monkeypatch):
    meter, sent = host_tool(monkeypatch, tempo=136.0)
    with pytest.raises(Invalid, match="30.4 s at 136 BPM.*68 whole beats"):
        meter(100, 169)
    assert [method for method, _p in sent] == ["session_info"]
    meter(100, 168)  # exactly 30 s
    assert sent[-1][0] == "meter_range"


def launch_state(snap):
    result = snap["result"]
    return result.get("cleanup", {}).get("result", result)["restored"]["launch_position"]["state"]


def test_the_launch_position_is_used_and_put_back(rig):
    rig.begin()
    rig.sampling()
    assert rig.song.start_time == 100.0
    snap = rig.run()
    assert snap["state"] == "ready", snap
    assert rig.song.start_time == MARKER and rig.song.current_song_time == 8.0
    assert launch_state(snap) == "restored"


def test_a_live_without_a_launch_position_continues_from_the_playhead(rig):
    del rig.song.start_time
    rig.begin()
    snap = rig.run()
    assert snap["state"] == "ready" and "launch_position" not in snap["result"]["restored"], snap


def test_a_launch_position_live_overrides_is_rejected_without_playing(rig, monkeypatch):
    del rig.song.start_time
    monkeypatch.setattr(Song, "start_time", property(lambda s: 0.0, lambda s, v: None), False)
    monkeypatch.setattr(Song, "start_playing", lambda s: pytest.fail("played"))
    rig.begin()
    rejected(rig.run(), "wrong_launch_position")
    assert rig.song.current_song_time == 8.0


def lagging_launch(rig, monkeypatch):
    """A launch position that reads back one tick after it was written."""
    del rig.song.start_time
    at, asked, tick = [MARKER], [], rig.d.operations.tick
    monkeypatch.setattr(
        Song, "start_time", property(lambda s: at[0], lambda s, v: asked.append(v)), False
    )

    def settle_first():
        if asked:
            at[0] = asked.pop()
        tick()

    monkeypatch.setattr(rig.d.operations, "tick", settle_first)
    return at


def test_a_launch_position_that_applies_late_is_waited_for(rig, monkeypatch):
    at = lagging_launch(rig, monkeypatch)
    rig.begin()
    snap = rig.run()
    assert snap["state"] == "ready" and at[0] == MARKER, snap


def test_a_launch_position_the_user_moved_is_kept_and_the_rest_restored(rig):
    rig.song.loop, rig.song.loop_start, rig.song.loop_length = True, 96.0, 6.0
    rig.begin()
    rig.sampling()
    rig.song.start_time = 64.0
    snap = rig.run()
    assert snap["state"] == "ready" and launch_state(snap) == "left_to_user", snap
    assert rig.song.start_time == 64.0 and rig.song.current_song_time == 8.0 and rig.song.loop


def test_a_refused_launch_position_does_not_stop_the_other_returns(rig, monkeypatch):
    rig.song.loop, rig.song.loop_start, rig.song.loop_length = True, 96.0, 6.0
    rig.begin()
    rig.sampling()

    def refuse(self, value):
        raise ValueError("D:/Music/someone/private.als")

    del rig.song.start_time
    monkeypatch.setattr(Song, "start_time", property(lambda s: 100.0, refuse), raising=False)
    snap = rig.run()
    assert snap["reason"] == "cleanup_failed" and "private" not in json.dumps(snap), snap
    assert launch_state(snap) == "not_restored"
    assert rig.song.current_song_time == 8.0 and rig.song.loop and not rig.song.is_playing
    # Nothing here could move it, so it must not lock the transport.
    assert rig.d("transport", {"generation": rig.gen, "action": "play"})["is_playing"] is True


@pytest.mark.parametrize("carried", ["playhead", "launch"])
def test_positions_that_carry_each_other_both_come_back(rig, monkeypatch, carried):
    at = {"playhead": 8.0, "launch": MARKER}
    del rig.song.current_song_time, rig.song.start_time

    def prop(name):
        def write(song, value):
            at[name] = value
            if name != carried and not song.is_playing:
                at[carried] = value

        return property(lambda s: at[name], write)

    monkeypatch.setattr(Song, "current_song_time", prop("playhead"), raising=False)
    monkeypatch.setattr(Song, "start_time", prop("launch"), raising=False)
    rig.begin()
    snap = rig.run()
    assert snap["state"] == "ready" and at == {"playhead": 8.0, "launch": MARKER}, snap


@pytest.mark.parametrize("ending", ["tick", "disconnect"])
@pytest.mark.parametrize("playing", [True, False])
def test_a_user_seek_during_startup_wins(rig, ending, playing):
    rig.begin()
    rig.until(lambda _s: rig.song.is_playing)
    rig.song.current_song_time, rig.song.is_playing = 50.0, playing
    if ending == "disconnect":
        rig.d.operations.invalidate()
        snap = rig.snap()
    else:
        snap = rejected(rig.run(), "position_jump")
    assert 50.0 <= rig.song.current_song_time < 51 and not rig.song.is_playing, snap
    assert rig.song.start_time == MARKER


def test_a_user_seek_before_playback_wins(rig):
    rig.begin()
    rig.tick()
    rig.song.current_song_time = 50.0
    rejected(rig.run(), "wrong_seek")
    assert rig.song.current_song_time == 50.0 and rig.song.start_time == MARKER


def test_a_wrong_start_is_still_put_back_by_the_finalizer(rig):
    rig.song.resume_at = MARKER
    rig.begin()
    rig.until(lambda _s: rig.song.is_playing)
    rig.d.operations.invalidate()
    assert rig.song.current_song_time == 8.0 and rig.song.start_time == MARKER


def test_a_playhead_that_did_not_come_back_can_be_moved_with_jump_to(rig, monkeypatch):
    rig.begin()
    rig.sampling()
    refuse_playhead(monkeypatch, rig.song)
    stall(rig)
    monkeypatch.undo()
    rig.song.current_song_time = 104.0
    rig.d.operations.prior(rig.op).hold.__self__.parked = 104.0
    write = {"generation": rig.gen}
    assert rig.d("transport", {**write, "action": "play"})["code"] == "transport_busy"
    assert "code" not in rig.d("transport", {**write, "action": "jump_to", "beats": 8})
    assert rig.d("transport", {**write, "action": "play"})["is_playing"] is True


def test_recording_and_capture_are_refused_while_measuring(rig):
    rig.song.can_capture_midi = True
    rig.song.capture_midi = lambda _d: pytest.fail("captured")
    rig.begin()
    rig.sampling()
    on = {"action": "arrangement_record", "value": True, "length": 2}
    for params in (on, {"action": "capture_midi"}):
        assert rig.d("record", {"generation": rig.gen, **params})["code"] == "transport_busy"
    assert not rig.song.record_mode and rig.run()["state"] == "ready"


def test_a_measurement_is_refused_while_recording(rig):
    on = {"action": "arrangement_record", "value": True, "length": 2}
    assert "code" not in rig.d("record", {"generation": rig.gen, **on})
    refused = rig.d("meter_range", {"generation": rig.gen, "start": 100, "end": 104})
    assert refused["code"] == "transport_busy", refused


@pytest.mark.parametrize("ending", ["tick", "disconnect"])
def test_a_user_seek_during_a_startup_without_a_launch_position_wins(rig, ending):
    """Without ``start_time`` no beat during startup counted as a user's seek, so beat 300 was
    sent back to 8."""
    del rig.song.start_time
    rig.begin()
    rig.until(lambda _s: rig.song.is_playing)
    rig.song.current_song_time = 300.0
    if ending == "disconnect":
        rig.d.operations.invalidate()
        result = rig.snap()["result"]["cleanup"]["result"]
    else:
        result = rejected(rig.run(), "position_jump")["result"]
    assert 300.0 <= rig.song.current_song_time < 301 and not rig.song.is_playing, result
    assert result["restored"]["playhead"]["state"] == "left_to_user", result


@pytest.mark.parametrize("ending", ["tick", "disconnect"])
def test_a_wrong_start_without_a_launch_position_is_still_put_back(rig, monkeypatch, ending):
    del rig.song.start_time
    monkeypatch.setattr(Song, "continue_playing", lambda s: s.__dict__.update(
        current_song_time=8.0, is_playing=True))  # fmt: skip
    rig.begin()
    rig.until(lambda _s: rig.song.is_playing)
    if ending == "disconnect":
        rig.d.operations.invalidate()
    else:
        rejected(rig.run(), "wrong_start")
    assert rig.song.current_song_time == 8.0 and not rig.song.is_playing


def active_launch_writes(monkeypatch, song):
    """Launch-position writes made while the transport plays or a record switch is on."""
    at, bad = {"launch": song.start_time}, []

    def write(self, value):
        if self.is_playing or dom_meter._recording(self):
            bad.append(value)
        at["launch"] = value

    prop = property(lambda _s: at["launch"], write)
    monkeypatch.setattr(Song, "start_time", prop, raising=False)
    return bad


@pytest.mark.parametrize("ending", ["tick", "disconnect"])
@pytest.mark.parametrize(
    ("phase", "switch"),
    [
        ("seek", "is_playing"),
        ("seek", "record_mode"),
        ("sample", "session_record"),
        ("restore", "arrangement_overdub"),
    ],
)
def test_a_transport_the_user_took_over_keeps_its_launch_position(
    rig, monkeypatch, phase, switch, ending
):
    """The return wrote ``start_time`` under a playback or recording the user had started."""
    bad = active_launch_writes(monkeypatch, rig.song)
    rig.begin()
    rig.tick()  # the seek: playhead and launch position at 100, still stopped
    if phase != "seek":
        rig.sampling()
    if phase == "restore":
        rig.until(lambda _s: not rig.song.is_playing)  # our stop; nothing sent back yet
    setattr(rig.song, switch, True)
    if ending == "disconnect":
        rig.d.operations.invalidate()
        result = rig.snap()["result"]["cleanup"]["result"]
    else:
        result = rig.run()["result"]
    assert bad == [] and rig.song.start_time == 100, result
    assert getattr(rig.song, switch) is True
    assert result["restored"]["transport"] == "left_to_user", result
    assert result["restored"]["launch_position"]["state"] == "left_to_user", result
    assert "cleanup_errors" not in result and result.get("status") != "cleanup_failed"
