"""Recorded automation: ``record_automation`` writes track automation over existing clips.

Live gives scripts no envelope on the Arrangement (P-10), but it records parameter changes while
Arrangement Record and Automation Arm are on. One step task plays the range once with the same
checked run as ``meter_range`` (``dom_meter._Run``: seek, play, watch, stop, put back) and moves
the parameters on the way. The record switches go on only once playback is seen at the expected
beats, a moment before ``start``, and off before the stop, so a wrong start records nothing.

With no track armed Live records no clips. Some controller scripts (MPK mini IV, Push) arm the
selected track implicitly: ``arm`` reads off and Live still records a clip over what is there. They
set it again at once, so clearing it does not last. Main is selected for the take instead, before
anything moves, and the selection goes back at the end. Nothing plays until no track reads armed,
an arm during the take ends it, and the clip count of every track is compared afterwards. A playing
Session clip would be recorded too, armed or not, so it refuses the take.

Changes land on Live's display tick, about ten a second: a step is sent on the last tick before
its beat, so it comes up to a tick early, never on top of the first note.

Live records no change for a write that equals the value the parameter already has, and what was
there takes over again. A first point like that is sent a touch off, then exactly a tick later.
"""

from .core import Invalid
from .dom_common import WRITE, Refused, _number, require
from .dom_meter import (
    EPS,
    MAX_SECONDS,
    SEEK_WAIT,
    TASK_LIMIT,
    TICK_SECONDS,
    _recording,
    _Run,
    _run_time,
    launch_position,
)

CAPABILITIES = {
    "automation.record": ("supported", "Arrangement Record with Automation Arm, parameter writes"),
}

MAX_TARGETS = 16
MAX_POINTS = 513
LEAD_SECONDS = 1.0  # of playback before ``start``, for the record switch to read back
TAIL_SECONDS = 0.4  # after ``end`` at most; the run ends a tick after the last move
ARM_SECONDS = 0.7  # of the lead-in, for a controller's implicit arm to follow the selection
CLEAR_TICKS = 2
LATE_SECONDS = 0.5
NUDGE = 0.001  # of the parameter's range: 0.04 dB on a fader
PARAM_KINDS = ("param", "mixer_param")


class _Move:
    """One parameter's part of the take."""

    def __init__(self, param, points, ramp):
        self.param, self.points, self.ramp = param, points, ramp
        # Without earlier automation nothing brings the value back after the last point.
        self.automated = bool(getattr(param, "automation_state", 0))
        self.touched = self.done = False
        self.base = self.last = None
        self.writes = []

    def value(self, beat):
        before = [p for p in self.points if p[0] <= beat + EPS] or self.points[:1]
        t0, v0 = before[-1]
        if not self.ramp or len(before) == len(self.points) or beat <= t0:
            return v0
        t1, v1 = self.points[len(before)]
        return v0 + (v1 - v0) * (beat - t0) / (t1 - t0)

    def nudged(self, value):
        """``value``, or one just beside it when the parameter is there already."""
        low, high = self.param.min, self.param.max
        off = (high - low) * NUDGE
        if self.param.is_quantized or abs(value - self.base) >= off / 2:
            return value
        return value - off if value - off >= low else value + off

    def write(self, at, value):
        if value != self.last:
            self.param.value = self.last = value
            self.writes.append([round(at, 3), value])

    def step(self, at, reach, start, end):
        """One tick at beat ``at``; the next one comes at about ``reach``."""
        if self.done or reach < start:
            return
        first = not self.touched
        if first:
            self.base, self.touched = self.param.value, True
            self.param.begin_gesture()
        if reach >= end:
            self.let_go(at)
        else:
            value = self.value(max(at, start) if self.ramp else reach)
            self.write(at, self.nudged(value) if first else value)

    def let_go(self, at):
        """The value before the take, then the end of the gesture; once."""
        if self.touched and not self.done:
            self.done = True
            try:
                if not self.automated:
                    self.write(at, self.base)
            finally:
                self.param.end_gesture()


def _clip_counts(song):
    counts = []
    for track in song.tracks:
        try:
            counts.append(len(track.arrangement_clips))
        except Exception:  # noqa: BLE001 - group tracks have none
            counts.append(None)
    return counts


class _Take(_Run):
    METHOD = "record_automation"

    def __init__(self, ctx, params, moves, start, end):
        song = ctx.song
        per_second = float(song.tempo) / 60.0
        lead = min(start, LEAD_SECONDS * per_second)
        stop = end + TAIL_SECONDS * per_second
        seconds = (stop - start + lead) / per_second
        super().__init__(ctx, params, [], start - lead, stop, seconds, 0)
        self.moves, self.first, self.last_beat = moves, start, end
        self.armed = self.seen = self.sent = False
        self.clear = 0  # ticks in a row without an armed track
        self.again = False  # the last selection write was Main
        self.selected = None  # the track this take took the selection from
        self.arm_was = bool(song.session_automation_record)
        self.clips = _clip_counts(song)

    def recording(self):
        active = _recording(self.ctx.song)
        return [name for name in active if not (self.armed and name == "record_mode")]

    def reach(self, at, seconds=TICK_SECONDS):
        return at + seconds * float(self.ctx.song.tempo) / 60.0

    def disarmed(self, song):
        """No track read armed for ``CLEAR_TICKS`` ticks; takes the selection off one that does.
        Live was seen ignoring every switch to Main until the selected track was selected again,
        so the ticks alternate between the two."""
        self.clear = 0 if _armed(song) else self.clear + 1
        now = song.view.selected_track if _implicit(song) else song.master_track
        if now != song.master_track:
            if self.selected is None:
                self.selected = now
            self.again = not self.again
            song.view.selected_track = song.master_track if self.again else now
        return self.clear >= CLEAR_TICKS

    def still_armed(self, song):
        names = ", ".join(repr(track.name) for track in _armed(song))
        return self.reject("track_armed", f"{names} stays armed and would record a clip")

    def tick_seek(self):
        song = self.ctx.song
        if not (self.moved or song.is_playing or self.recording()):
            self.policy()
            if not self.disarmed(song):
                return self.still_armed(song) if self.late() else None
            self.enter("seek", SEEK_WAIT)
        return super().tick_seek()

    def take(self, at):
        song = self.ctx.song
        if not self.armed:
            self.policy()
            if not self.disarmed(song):
                if at <= self.reach(self.start, ARM_SECONDS):
                    return None
                return self.still_armed(song)
            self.armed = True
            song.session_automation_record = True
            song.record_mode = True
            return None
        if _armed(song):
            return self.reject("track_armed", "a track was armed during the take")
        if not song.record_mode:
            if self.seen:
                return self.reject("recording_stopped", f"recording was turned off near {at:g}")
            if at > self.reach(self.first, LATE_SECONDS):
                return self.reject("not_recording", "Live did not turn recording on in time")
            return None
        self.seen = True
        if self.sent:  # recording on would hold the last value over what follows
            return self.finish()
        for move in self.moves:
            move.step(at, self.reach(at), self.first, self.last_beat)
        self.sent = all(move.done for move in self.moves)
        return None

    def finish(self):
        if not all(move.done for move in self.moves):
            return self.reject("incomplete", "playback passed the end before every move was sent")
        return self.close({"status": "complete"})

    def reject(self, code, message):
        super().reject(code, message)
        self.out.pop("sample_count", None)
        if any(move.writes for move in self.moves):  # part of the range may be recorded
            self.out.update(status="unknown", code=code)

    def close(self, out):
        super().close(out)
        self.out["requested"] = {"start": self.first, "end": self.last_beat}

    def switches_off(self):
        song = self.ctx.song
        return not self.armed or (
            not song.record_mode and bool(song.session_automation_record) == self.arm_was
        )

    def release(self):
        song, errors = self.ctx.song, []

        def attempt(name, fn):
            try:
                fn()
            except Exception as exc:  # noqa: BLE001 - the next step still runs
                errors.append({"step": name, "error": type(exc).__name__})

        for move in self.moves:
            attempt("parameter", lambda m=move: m.let_go(float(song.current_song_time)))
        if self.armed:
            attempt("record_mode", lambda: setattr(song, "record_mode", False))
            attempt(
                "session_automation_record",
                lambda: setattr(song, "session_automation_record", self.arm_was),
            )
        return errors + super().release()

    def settle(self):
        if not self.late() and not self.switches_off():
            return None
        return super().settle()

    def reselect(self):
        """Give the selection back once nothing records, unless the user selected another track."""
        track, self.selected = self.selected, None
        try:
            view = self.ctx.song.view
            if track is not None and view.selected_track == self.ctx.song.master_track:
                view.selected_track = track
        except Exception as exc:  # noqa: BLE001 - reported
            self.errors.append({"step": "selection", "error": type(exc).__name__})

    def report(self, observed=True):
        if self.switches_off():
            self.reselect()
        out = super().report(observed)
        out["written"] = [
            {"parameter": m.param.name, "was": m.base, "writes": m.writes} for m in self.moves
        ]
        off = self.switches_off()
        out["restored"]["record_switches"] = "restored" if off else "not_restored"
        if not off:
            out["status"] = "cleanup_failed"
        elif _clip_counts(self.ctx.song) != self.clips:
            out.update(status="unknown", code="clips_changed")
        return out

    def unresolved(self):
        return not self.switches_off() or super().unresolved()


def _points(item, param, start, end, where):
    raw = item.get("points")
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_POINTS:
        raise Invalid(f"{where}.points: give 1..{MAX_POINTS} points")
    out = []
    for i, p in enumerate(raw):
        if not isinstance(p, dict):
            raise Invalid(f"{where}.points[{i}] must be an object")
        time = float(_number(p.get("time"), f"{where}.points[{i}].time", start, end))
        if time >= end or (out and time <= out[-1][0]):
            raise Invalid(f"{where}.points must increase and stay before 'end'")
        value = _number(p.get("value"), f"{where}.points[{i}].value", param.min, param.max)
        out.append((time, float(value)))
    return out


def _armable(song):
    """Group tracks raise when asked for either arm."""
    return [track for track in song.tracks if track.can_be_armed]


def _implicit(song):
    return [track for track in _armable(song) if getattr(track, "implicit_arm", False)]


def _armed(song):
    """The tracks that would record a clip."""
    return [t for t in _armable(song) if t.arm or getattr(t, "implicit_arm", False)]


def check_recordable(ctx):
    """Refuse a run with Arrangement Record when it would record or play anything else."""
    song = ctx.song
    ctx.operations.check_transport()
    if getattr(song, "back_to_arranger", False):
        raise Refused("arrangement_overridden", "Session overrides Arrangement")
    if any(getattr(track, "playing_slot_index", -1) >= 0 for track in song.tracks):
        raise Refused("session_playing", "a playing Session clip would be recorded; stop it first")
    if _recording(song):
        raise Refused("recording_active", f"{_recording(song)[0]} is on")
    if song.is_playing:
        raise Refused("transport_playing", "Live is playing; stop the transport first")
    if getattr(song, "punch_in", False) or getattr(song, "punch_out", False):
        raise Refused("punch_on", "punch in or out would cut the recording; turn it off first")
    armed = sum(1 for track in _armable(song) if track.arm)
    if armed:
        raise Refused("track_armed", f"{armed} armed track(s) would record clips; disarm them")
    if launch_position(song) is None:
        raise Refused("unsupported", "this Live cannot start playback at a chosen beat")


def record_automation(ctx, p, t):
    song = ctx.song
    members = ((song, "record_mode"), (song, "session_automation_record"), (song, "start_playing"))
    state = require(ctx, "automation.record", members)
    start = float(_number(p.get("start"), "start", 0.0))
    end = float(_number(p.get("end"), "end", 0.0))
    if end <= start:
        raise Invalid("'end' must be after 'start'")
    if end > float(song.song_length) + EPS:
        raise Invalid(f"beat {end:g} is past the end of this song at beat {song.song_length:g}")
    seconds = (end - start) * 60.0 / float(song.tempo)
    if seconds > MAX_SECONDS:
        most = int(MAX_SECONDS * float(song.tempo) / 60.0)
        raise Invalid(
            f"the range is {seconds:.1f} s at this tempo; at most {MAX_SECONDS:g} s, {most} beats"
        )
    items, moves = p.get("targets"), []
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_TARGETS:
        raise Invalid(f"'targets' must list 1..{MAX_TARGETS} parameters")
    for i, item in enumerate(items):
        where, resolved = f"targets[{i}]", t["targets"][i]
        if resolved.path[-1][0] not in PARAM_KINDS:
            raise Invalid(f"{where}: must be a parameter reference")
        param = resolved.obj
        if any(param == m.param for m in moves):
            raise Invalid(f"{where}: {param.name!r} is listed twice")
        ramp = item.get("ramp", False)
        if not isinstance(ramp, bool) or (ramp and param.is_quantized):
            raise Invalid(f"{where}.ramp: needs true/false and a continuous parameter")
        if not getattr(param, "is_enabled", True):
            raise Refused("parameter_disabled", f"{param.name!r} is controlled by something else")
        moves.append(_Move(param, _points(item, param, start, end, where), ramp))
    check_recordable(ctx)
    run = _Take(ctx, dict(p), moves, start, end)
    task = ctx.operations.start_task(
        "record_automation",
        run.step,
        timeout=_run_time(seconds + LEAD_SECONDS + TAIL_SECONDS) + SEEK_WAIT,
        finalize=run.finalize,
        hold=run.unresolved,
        limit=TASK_LIMIT,
    )
    return {
        "operation": task,
        "parameters": [m.param.name for m in moves],
        "seconds": seconds,
        "unverified": ["automation.record"] if state == "unverified" else [],
    }


METHODS = {"record_automation": (record_automation, WRITE, (("targets", "ref", "any"),))}
