"""``record_automation`` through the real bridge gate, on the fake transport of test_meter_range."""

import pytest

from test_meter_range import Rig, rejected


class Param:
    """A mixer parameter that notes every write with the record switches at that moment."""

    is_quantized, is_enabled, automation_state = False, True, 0
    min, max, name = 0.0, 1.0, "Track Volume"

    def __init__(self, song):
        self.song, self._value, self.log = song, 0.5, []

    @property
    def value(self):
        return self._value

    @value.setter
    def value(self, new):
        on = self.song.record_mode and self.song.session_automation_record
        self._value = new
        self.log.append((round(self.song.current_song_time, 2), new, on))

    def begin_gesture(self):
        self.log.append("begin")

    def end_gesture(self):
        self.log.append("end")


class GroupTrack:
    """Live raises for both arms of a track that cannot be armed."""

    can_be_armed, arrangement_clips, name = False, (), "group"

    @property
    def arm(self):
        raise RuntimeError("Main, group and Return Tracks have no arm")

    implicit_arm = arm


class ArmingView:
    """The selection with a controller script that arms the selected track implicitly."""

    def __init__(self, song):
        self.song, self.stuck, self.deaf, self._selected = song, False, False, None

    @property
    def selected_track(self):
        return self._selected

    @selected_track.setter
    def selected_track(self, track):
        if self.deaf and track is not self._selected:  # until the selected track is set again
            return
        self.deaf = False
        self._selected = track
        for other in self.song.tracks:
            if other.can_be_armed and not self.stuck:
                other.implicit_arm = other is track


class Mixer:
    def __init__(self, song):
        self.volume = Param(song)


class AutoRig(Rig):
    def __init__(self):
        super().__init__()
        self.song.session_automation_record = False
        for track in self.song.tracks:
            track.mixer_device, track.arrangement_clips = Mixer(self.song), ["a clip"]
            track.can_be_armed, track.arm, track.implicit_arm = True, False, False
        self.song.tracks.append(GroupTrack())
        self.volume = self.song.tracks[0].mixer_device.volume

    def call(self, points=((100, 0.7), (102, 0.6)), ramp=False, start=100, end=104):
        sel = {"kind": "mixer_param", "track": 0, "role": "volume"}
        ref = self.d("ref_issue", {"targets": [sel]})["refs"][0]
        target = {
            "ref": ref["ref"],
            "kind": ref["kind"],
            "points": [{"time": t, "value": v} for t, v in points],
            "ramp": ramp,
        }
        params = {"generation": self.gen, "start": start, "end": end, "targets": [target]}
        return self.d("record_automation", params)


@pytest.fixture
def rig():
    return AutoRig()


def switches(song):
    return song.record_mode, song.session_automation_record, song.is_playing


def test_steps_are_recorded_before_their_beat_and_everything_goes_back(rig):
    rig.begin()
    snap = rig.run()
    assert snap["state"] == "ready", snap
    log = rig.volume.log
    assert log[0] == "begin" and log[-1] == "end"
    writes = log[1:-1]
    assert [w[1] for w in writes] == [0.7, 0.6, 0.5] and all(w[2] for w in writes)
    for (at, _v, _on), beat in zip(writes, (100, 102, 104), strict=True):
        assert beat - 0.45 <= at <= beat
    assert switches(rig.song) == (False, False, False) and rig.song.current_song_time == 8.0
    assert snap["result"]["restored"]["record_switches"] == "restored"


def test_a_ramp_glides_and_existing_automation_takes_over_again_at_the_end(rig):
    rig.volume.automation_state = 1
    rig.begin(points=((100, 0.2), (104 - 0.01, 0.8)), ramp=True)
    assert rig.run()["state"] == "ready"
    values = [w[1] for w in rig.volume.log[1:-1]]
    assert values == sorted(values) and len(values) > 10 and 0.7 < values[-1] <= 0.8


def test_a_first_point_equal_to_the_current_value_still_sends_a_change(rig):
    """Live records nothing for a write that changes nothing (LAPS, 2027-01-01)."""
    rig.volume.automation_state = 1
    rig.begin(points=((100, 0.5),))
    assert rig.run()["state"] == "ready"
    values = [w[1] for w in rig.volume.log[1:-1]]
    assert values == [pytest.approx(0.499), 0.5]


def test_a_wrong_start_records_nothing(rig):
    rig.song.resume_at = 417.0
    rig.begin()
    rejected(rig.run(), "wrong_start")
    assert rig.volume.log == [] and switches(rig.song) == (False, False, False)


def test_stopping_midway_ends_the_recording_and_says_part_was_written(rig):
    rig.begin()
    rig.sampling(past=101.0)
    rig.song.stop_playing()
    snap = rig.run()
    assert snap["state"] == "unknown" and snap["reason"] == "transport_stopped", snap
    assert rig.volume.value == 0.5 and rig.volume.log[-1] == "end"
    assert switches(rig.song) == (False, False, False)


def test_a_disconnect_turns_the_record_switches_off(rig):
    rig.begin()
    rig.sampling(past=101.0)
    rig.d.operations.invalidate()
    assert switches(rig.song) == (False, False, False) and rig.volume.value == 0.5


def test_armed_tracks_refuse_before_anything_changes(rig):
    rig.song.tracks[1].arm = True
    assert rig.call()["code"] == "track_armed"
    assert rig.song.current_song_time == 8.0 and rig.volume.log == []


def test_a_controllers_implicit_arm_is_gone_before_recording_starts(rig):
    """A controller arms the selected track again at once, and Live records over its clips."""
    view = rig.song.view = ArmingView(rig.song)
    view.selected_track = track = rig.song.tracks[1]
    assert track.implicit_arm
    view.deaf = True
    rig.begin()
    rig.sampling(past=101.0)
    assert rig.song.record_mode and not track.implicit_arm
    assert rig.run()["state"] == "ready"
    assert view.selected_track is track and track.implicit_arm


def test_an_implicit_arm_that_stays_records_nothing(rig):
    rig.song.view = ArmingView(rig.song)
    rig.song.view.selected_track = rig.song.tracks[1]
    rig.song.view.stuck = True
    rig.begin()
    rig.song.start_playing = None  # nothing may play
    rejected(rig.run(), "track_armed")
    assert rig.volume.log == [] and switches(rig.song) == (False, False, False)


def test_a_playing_session_clip_refuses_because_live_would_record_it(rig):
    rig.song.tracks[1].playing_slot_index = 0
    assert rig.call()["code"] == "session_playing"


def test_a_track_armed_during_the_take_ends_it(rig):
    rig.begin()
    rig.sampling(past=101.0)
    rig.song.tracks[1].implicit_arm = True
    snap = rig.run()
    assert snap["reason"] == "track_armed" and switches(rig.song) == (False, False, False)
