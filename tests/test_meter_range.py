"""``meter_range`` through the real bridge gate, on a fake transport with a fake clock."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "remote_script"))

from AbletonLiveMCP import dom_meter  # noqa: E402
from AbletonLiveMCP.handlers import make_dispatch  # noqa: E402
from AbletonLiveMCP.safety import Safety  # noqa: E402

MARKER = 417.0  # where Live's own start position sits: start_playing resumes there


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
        self.resume_at = None  # a Live whose continue_playing ignores the playhead

    def start_playing(self):
        self.current_song_time, self.is_playing = MARKER, True

    def continue_playing(self):
        if self.resume_at is not None:
            self.current_song_time = self.resume_at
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
    rig.begin(tracks=[0, 1, "return:0"])
    assert not rig.song.is_playing and rig.song.current_song_time == 8.0  # nothing blocks the call
    snap = rig.run()
    assert snap["state"] == "ready", snap
    data = snap["result"]["measurement"]
    assert data["units"] == "live_meter_normalized_0_to_1" and data["is_db"] is False
    assert [t["track"] for t in data["tracks"]] == [0, 1, "return:0", "master"]
    assert [t["peak"] for t in data["tracks"]] == [0.5, 0.7, 0.1, 0.9]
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
    monkeypatch.setattr(Song, "continue_playing", lambda s: pytest.fail("played"))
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


def test_a_track_without_audio_output_is_refused(rig):
    rig.song.tracks[1].has_audio_output = False
    with pytest.raises(ValueError, match="no audio output"):
        rig.call(tracks=[1])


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
    monkeypatch.setattr(Song, "continue_playing", lambda s: None)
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
    rig.begin(end=158, tracks=[0, 1])
    snap = rig.run()
    assert snap["state"] == "ready", snap
    data = snap["result"]["measurement"]
    assert data["sample_count"] > 250 and len(data["beats"]) <= dom_meter.MAX_POINTS
    assert data["tracks"][-1]["peak"] == 0.9


def test_host_tool_sends_the_range_and_generation(monkeypatch):
    from abletonlivemcp.tools import session

    sent = []
    monkeypatch.setattr(session, "_generation", lambda: 7)
    monkeypatch.setattr(session, "_call", lambda m, p=None: sent.append((m, p)) or {})
    session.live_meter_range.__wrapped__(100, 104, [0, "master"])
    assert sent == [
        (
            "meter_range",
            {"start": 100, "end": 104, "tracks": [0, "master"], "min_samples": 5, "generation": 7},
        )
    ]
