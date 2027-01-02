"""Meter domain: ``meter_range`` plays one bounded beat range and samples track meters on ticks.

One step task (``operations.start_task``) seeks the stopped playhead and Live's launch position
(``Song.start_time``) to ``start``, observes both there on a later tick, starts playback, and on
every tick reads the playhead once and then every track's output meters, so all tracks of a
sample share one beat. Nothing blocks Live. It then stops, puts the playhead, the launch position
and the loop switch back, each on its own, and observes them.

Playback starts with ``start_playing``, which starts from the launch position. In Live 12.4.17
``continue_playing`` after a seek to 12 played from 5.946, so it is used only when Live has no
``start_time``. Whatever Live does, the first playing beat must be the requested one and every
later beat must follow from the elapsed time, otherwise the measurement is rejected and carries
no values.

Values are Live's own normalized meter positions (0.0..1.0), not dB, LUFS or true peak, sampled
about ten times a second: a short transient between ticks can be missed.

Endings: ``complete`` (task ``ready``); ``not_applied`` with ``rejected`` (task ``failed``: no
measurement, nothing of ours left changed); ``cleanup_failed`` (task ``unknown``: ``restored``
says what is not back, or what the finalizer could not see back). What the user does wins: a
transport they stopped stays stopped where they left it, a playhead they moved stays there, and a
recording they started is never stopped. Live may play on for a tick after our stop: that is not
a user's move. A wrong start by Live runs from where it was before, so any other beat during
startup is a user's seek (``_Run.strayed``), with or without a launch position. While the user
plays or records, the launch position is not written either: it stays where it is and reads
``left_to_user``. After a failed cleanup the transport stays reserved (``_Run.unresolved``) until
a readback shows the state back or taken over by the user. A launch position that is not back is
reported but reserves nothing: no tool here can move it.
"""

import math

from .core import Invalid, Refused, log_failure
from .dom_arrangement import _send_playhead
from .dom_common import WRITE, _index, _number, owner_node, require

CAPABILITIES = {
    "meter.range": ("supported", "ranges and sections played and put back on Live 12.4.17"),
}

MAX_TRACKS = 16  # Main included
MAX_SECONDS = 30.0  # of playback at the current tempo
MAX_POINTS = 64  # returned timeline points; more samples are merged, keeping each peak
MIN_SAMPLES, MAX_MIN_SAMPLES = 5, 100
TICK_SECONDS = 0.1  # Live's display tick
EPS = 1e-3
SEEK_WAIT = 2.0
START_WAIT = 3.0  # Link start/stop sync may hold playback for a moment
RESTORE_WAIT = 3.0
JUMP_SLACK = 0.5  # seconds of playback a beat may be ahead of the elapsed time
STOP_SLACK = 2 * TICK_SECONDS  # playback after our stop, beyond the elapsed time
MAX_GAP = 1.0  # seconds of playback without a sample
TASK_LIMIT = 60.0
MAX_SECTIONS = 24  # ranges one call measures, each played and put back on its own
MAX_TOTAL_SECONDS = 120.0  # of playback over all sections of a call
SECTIONS_TASK_LIMIT = MAX_TOTAL_SECONDS * 1.25 + MAX_SECTIONS * 10.0
UNITS = "live_meter_normalized_0_to_1"
# Level of a meter position. Measured on Live 12.4.17 with a 997 Hz sine from -60 to 0 dBFS: a
# straight line, within 0.1 dB. Short hits between two samples are missed, so a drum's peak can
# read a few dB low when the range holds only a few of them.
DB_PER_UNIT, DB_AT_ZERO = 76.0, -70.0
RECORD_SWITCHES = ("record_mode", "session_record", "arrangement_overdub")


def _recording(song):
    return [name for name in RECORD_SWITCHES if getattr(song, name, False)]


def launch_position(song):
    """``Song.start_time``, where ``start_playing`` starts; None when Live cannot say."""
    try:
        at = float(song.start_time)
        return at if math.isfinite(at) and callable(song.start_playing) else None
    except Exception:  # noqa: BLE001 - missing or unreadable: the caller goes without it
        return None


def _tracks(song, p):
    """``([(selector, track)], skipped)`` with Main last. A track without audio output (a MIDI
    track with no instrument) has no meter: it is skipped and named, not a reason to refuse."""
    sels = p.get("tracks") or []
    if not isinstance(sels, list):
        raise Invalid("'tracks' must be a list of track selectors")
    sels = [s for s in sels if s != "master"] + ["master"]
    if len(sels) > MAX_TRACKS:
        raise Invalid(f"at most {MAX_TRACKS} tracks at once, Main included")
    out, skipped = [], []
    for sel in sels:
        track = owner_node(song, sel)[1]
        if any(track == t for _s, t in out):
            raise Invalid(f"track {sel!r} is listed twice")
        if not getattr(track, "has_audio_output", True):
            skipped.append({"track": sel, "reason": "no audio output"})
            continue
        out.append((sel, track))
    return out, skipped


def _level(track, side):
    value = float(getattr(track, f"output_meter_{side}"))
    if not math.isfinite(value):
        raise ValueError("non-finite meter")
    return value


def _db(level):
    """dBFS of a meter position; None when the meter shows nothing."""
    return round(level * DB_PER_UNIT + DB_AT_ZERO, 1) if level > 0 else None


def _summary(tracks, samples, start, end, timeline):
    """Per-track peaks and means from ``[(beat, [(left, right), ...])]``, with the merged
    left/right ``timeline`` when it was asked for."""
    size = math.ceil(len(samples) / MAX_POINTS)
    groups = [samples[i : i + size] for i in range(0, len(samples), size)]
    beats = [s[0] for s in samples]
    edges = [start, *beats, end]
    rows = []
    for n, (sel, _track) in enumerate(tracks):
        peaks = [max(values[n]) for _b, values in samples]
        top = max(peaks)
        row = {
            "track": sel,
            "peak": round(top, 4),
            "peak_beat": round(beats[peaks.index(top)], 3),
            "mean": round(sum(peaks) / len(peaks), 4),
        }
        row["peak_db_approx"], row["mean_db_approx"] = _db(row["peak"]), _db(row["mean"])
        if timeline:
            row["left"] = [round(max(v[n][0] for _b, v in g), 4) for g in groups]
            row["right"] = [round(max(v[n][1] for _b, v in g), 4) for g in groups]
        rows.append(row)
    out = {
        "units": UNITS,
        "is_db": False,
        "sample_count": len(samples),
        "first_beat": beats[0],
        "last_beat": beats[-1],
        "largest_gap_beats": max(b - a for a, b in zip(edges, edges[1:])),  # noqa: B905
        "tracks": rows,
    }
    if timeline:
        out["samples_per_point"] = size
        out["beats"] = [round(g[0][0], 3) for g in groups]  # first beat merged into each point
    return out


class _Run:
    """The tick-driven state of one measurement (phases: seek, start, sample, restore).
    ``dom_autorecord`` plays its range with the same run and replaces ``take`` and
    ``finish``."""

    METHOD = "meter_range"

    def __init__(self, ctx, params, tracks, start, end, seconds, min_samples):
        song = ctx.song
        self.ctx, self.params, self.tracks = ctx, params, tracks
        self.start, self.end, self.min_samples = start, end, min_samples
        self.previous = float(song.current_song_time)
        self.launch_was = launch_position(song)
        self.launch_set = self.keep_launch = False
        self.launch_own = [start, self.launch_was]  # any other launch position is the user's
        self.launch_error = None
        # A loop end inside the range would wrap playback; any other loop is left alone.
        self.loop_was = bool(song.loop)
        loop_end = float(song.loop_start) + float(song.loop_length)
        self.unloop = self.loop_was and start < loop_end <= end + 1.0
        self.loop_set = self.moved = self.started = False
        self.keep_playhead = self.keep_transport = False
        self.stopped = self.refused = False  # our stop was seen; Live refused the playhead
        self.parked = None  # where a failed return left the stopped playhead
        self.errors, self.restore_positions = [], ()
        self.samples, self.last = [], None
        self.play_limit = seconds * 1.25 + START_WAIT
        self.out = None
        self.enter("seek", SEEK_WAIT)

    def enter(self, phase, wait):
        self.phase, self.deadline = phase, self.ctx.operations.now() + wait

    def late(self):
        return self.ctx.operations.now() >= self.deadline

    # ---- one tick ---------------------------------------------------------------------
    def step(self):
        if self.phase == "restore":
            return self.settle()
        try:
            if getattr(self.ctx.song, "back_to_arranger", False):
                return self.reject("arrangement_overridden", "Session overrides Arrangement")
            return getattr(self, "tick_" + self.phase)()
        except Refused as exc:  # the write policy changed since the call
            return self.reject(f"refused:{exc.code}", exc.message)
        except Exception as exc:  # noqa: BLE001 - reject and still restore over several ticks
            log_failure(self.METHOD, exc)
            return self.reject("read_failed", f"Live refused a step ({type(exc).__name__})")

    def recording(self):
        """The record switches that are on and not ours."""
        return _recording(self.ctx.song)

    def policy(self):
        self.ctx.safety.check_policy(self.METHOD, self.params)

    def intruded(self):
        """A recording or loop change that is not ours: rejects, else None."""
        song = self.ctx.song
        active = self.recording()
        if active:
            self.keep_transport = self.keep_playhead = True
            return self.reject("recording_started", f"{active[0]} was turned on")
        if bool(song.loop) != (self.loop_was and not self.loop_set):
            return self.reject("loop_changed", "the loop switch was changed")
        return None

    def tick_seek(self):
        song = self.ctx.song
        if song.is_playing:
            self.keep_transport = self.keep_playhead = True
            return self.reject("transport_started", "playback was started by someone else")
        if self.recording():
            return self.intruded()
        if not self.moved:
            self.policy()
            if self.unloop:
                self.loop_set = True
                song.loop = False
            self.moved = True
            song.current_song_time = self.start
            if self.launch_was is not None:
                self.launch_set = True
                song.start_time = self.start
            return None
        at = float(song.current_song_time)
        if abs(at - self.start) > EPS:
            if self.late():
                return self.reject("wrong_seek", f"the playhead is at {at:g}, not {self.start:g}")
            return None
        if self.launch_set:
            launch = float(song.start_time)
            if abs(launch - self.start) > EPS:
                if self.late():
                    return self.reject(
                        "wrong_launch_position",
                        f"Live would start at beat {launch:g}, not {self.start:g}; a loop or "
                        "locator can override it",
                    )
                return None
        stop = self.intruded()
        if self.phase != "seek":
            return stop
        self.policy()
        self.started = True
        if self.launch_set:
            song.start_playing()
        else:
            song.continue_playing()
        self.enter("start", START_WAIT)
        self.last = (self.ctx.operations.now(), self.start, float(song.tempo))
        return None

    def tick_start(self):
        song = self.ctx.song
        at = float(song.current_song_time)
        wrong = self.follows(at)
        if wrong is not None:
            if self.strayed(at, bool(song.is_playing)):
                return self.reject("position_jump", wrong)
            return self.reject(
                "wrong_start", f"playback started at beat {at:g}, not {self.start:g}"
            )
        self.intruded()
        if self.phase != "start":
            return None
        if song.is_playing and at > self.start + EPS:
            self.enter("sample", self.play_limit)
            return self.tick_sample()
        if self.late():
            return self.reject("not_started", "Live did not start playing in time")
        return None

    def follows(self, at):
        """None when ``at`` follows from the last beat and the elapsed time, else what is wrong."""
        now, tempo = self.ctx.operations.now(), float(self.ctx.song.tempo)
        then, beat, was = self.last
        ahead = (now - then + JUMP_SLACK) * max(tempo, was) / 60.0
        if not beat - EPS <= at <= beat + ahead:
            return f"playback jumped from beat {beat:g} to {at:g}"
        return None

    def strayed(self, at, playing):
        """Before sampling: ``at`` is a beat that neither our seek and start nor a wrong start by
        Live explains, so the user moved the playhead."""
        song = self.ctx.song
        origins = [b for b in (self.launch_was, self.previous) if b is not None]
        if abs(at - self.start) <= EPS:
            return False
        if not playing:
            return all(abs(at - beat) > EPS for beat in origins)
        if not self.started:
            return True
        if self.follows(at) is None:
            return False
        if song.loop:
            origins.append(float(song.loop_start))
        then, _beat, was = self.last
        seconds, tempo = self.ctx.operations.now() - then, float(song.tempo)
        least = max(0.0, seconds - START_WAIT) * min(tempo, was) / 60.0
        most = (seconds + JUMP_SLACK) * max(tempo, was) / 60.0
        return not any(beat + least - EPS <= at <= beat + most for beat in origins)

    def tick_sample(self):
        song = self.ctx.song
        at = float(song.current_song_time)
        self.intruded()
        if self.phase != "sample":
            return None
        if not song.is_playing:
            self.keep_playhead = True
            return self.reject("transport_stopped", f"playback was stopped near beat {at:g}")
        wrong = self.follows(at)
        if wrong is not None:
            self.keep_playhead = True
            return self.reject("position_jump", wrong)
        self.last = (self.ctx.operations.now(), at, float(song.tempo))
        if at >= self.end:
            return self.finish()
        if self.late():
            return self.reject("timeout", f"playback only reached beat {at:g} in time")
        return self.take(at)

    def take(self, at):
        values = [(_level(t, "left"), _level(t, "right")) for _s, t in self.tracks]
        self.samples.append((at, values))
        return None

    def finish(self):
        song = self.ctx.song
        for sel, track in self.tracks:
            if owner_node(song, sel)[1] != track:
                return self.reject("tracks_changed", f"track {sel!r} is now another track")
        count = len(self.samples)
        if count < self.min_samples:
            return self.reject("too_few_samples", f"{count} samples, {self.min_samples} needed")
        timeline = bool(self.params.get("timeline"))
        data = _summary(self.tracks, self.samples, self.start, self.end, timeline)
        gap, most = data["largest_gap_beats"], MAX_GAP * float(song.tempo) / 60.0
        if gap > most:
            return self.reject("incomplete_coverage", f"{gap:.2f} beats passed without a sample")
        return self.close({"status": "complete", "measurement": data})

    # ---- ending -----------------------------------------------------------------------
    def reject(self, code, message):
        return self.close(
            {
                "status": "not_applied",
                "rejected": {"code": code, "message": message},
                "sample_count": len(self.samples),
            }
        )

    def close(self, out):
        self.out = {"requested": {"start": self.start, "end": self.end}, **out}
        song = self.ctx.song
        at = float(song.current_song_time)
        if self.phase == "sample" and self.follows(at) is not None:
            self.keep_playhead = True  # a jump in the same tick as another rejection
        elif self.phase != "sample" and self.moved and self.strayed(at, bool(song.is_playing)):
            self.keep_playhead = True
        self.errors = self.release()
        # A seek that never played may still be on its way to ``start``.
        self.restore_positions = (at,) if self.started else (at, self.start)
        self.last = (self.ctx.operations.now(), at, float(song.tempo))
        self.enter("restore", RESTORE_WAIT)
        return None  # observed from the next tick on

    def release(self):
        """Stop playback this call started and turn the loop back on; the failed steps."""
        song, errors = self.ctx.song, []
        try:
            if self.recording():
                self.keep_transport = self.keep_playhead = True
            if self.started and not self.keep_transport and song.is_playing:
                song.stop_playing()
        except Exception as exc:  # noqa: BLE001 - the loop is still restored
            errors.append({"step": "stop_playing", "error": type(exc).__name__})
        try:
            if self.loop_set and not song.loop:
                song.loop = True
        except Exception as exc:  # noqa: BLE001 - reported below
            errors.append({"step": "loop", "error": type(exc).__name__})
        return errors

    def launch_off(self):
        """The launch position is ours to put back and not back; notices one the user set."""
        if not self.launch_set or self.keep_launch:
            return False
        if self.keep_transport:  # the user plays or records: a write could move where they are
            self.keep_launch = True
            return False
        at = launch_position(self.ctx.song)
        if at is None:  # unreadable: still ours, not seen back
            return True
        if all(abs(at - beat) > EPS for beat in self.launch_own):
            self.keep_launch = True
            return False
        return abs(at - self.launch_was) > EPS

    def send_launch(self):
        """Put the launch position back; never raises, so the playhead's return still runs."""
        song = self.ctx.song
        try:
            target = min(self.launch_was, float(song.song_length))
            self.launch_own.append(target)
            song.start_time = target
            self.launch_error = None
        except Exception as exc:  # noqa: BLE001 - reported with the readback
            self.launch_error = type(exc).__name__

    def send_playhead(self):
        song = self.ctx.song
        if self.launch_set:  # Live may let the launch position follow
            self.launch_own.append(min(self.previous, float(song.song_length)))
        self.refused = _send_playhead(song, self.previous) is not None

    def coasted(self, at):
        """``at`` is where playback runs on to until Live carries out our stop (``STOP_SLACK``
        beyond the elapsed time), also when it wraps at the end of the loop."""
        song, (then, beat, was) = self.ctx.song, self.last
        seconds = self.ctx.operations.now() - then + STOP_SLACK
        reach = beat + seconds * max(float(song.tempo), was) / 60.0
        places = [at, at + float(song.loop_length)] if song.loop else [at]
        return any(beat - EPS <= place <= reach for place in places)

    def watch(self):
        """Read the transport after our stop and leave to the user what they changed since the
        last look; returns ``(playing, at)``."""
        song = self.ctx.song
        playing, at = bool(song.is_playing), float(song.current_song_time)
        # Someone else's start, or a recording they armed.
        if (playing and (self.stopped or not self.started)) or self.recording():
            self.keep_transport = self.keep_playhead = True
        stopping = self.started and not self.stopped  # up to the first look that sees the stop
        self.stopped = self.stopped or not playing
        if self.moved and not self.keep_playhead:
            if stopping and self.coasted(at):
                self.restore_positions = (at,)
                self.last = (self.ctx.operations.now(), at, float(song.tempo))
            elif all(abs(at - pos) > EPS for pos in self.restore_positions):
                self.keep_playhead = True
        return playing, at

    def settle(self):
        """One tick of the return: wait for the stop, then send back what is off, the playhead
        in steps. Either write may carry the other position along; the next tick corrects it."""
        song = self.ctx.song
        try:
            playing, at = self.watch()
            waiting = self.started and not self.keep_transport and playing
            if not waiting:
                launch = self.launch_off()
                head = self.moved and not self.keep_playhead and abs(at - self.previous) > EPS
                waiting = launch or head
                if waiting and not self.late():
                    places = (at, self.previous, min(self.previous, song.song_length))
                    self.restore_positions = places + ((self.launch_was,) if launch else ())
                    if launch:
                        self.send_launch()
                    if head:
                        self.send_playhead()
            if waiting and not self.late():
                return None
            return self.report()
        except Exception as exc:  # noqa: BLE001 - keep trying until the restore deadline
            log_failure(self.METHOD + " restore", exc)
            if not self.late():
                return None
            self.errors.append({"step": "readback", "error": type(exc).__name__})
            return {**self.out, "status": "cleanup_failed", "cleanup_errors": self.errors}

    def report(self, observed=True):
        song = self.ctx.song
        at, playing = float(song.current_song_time), bool(song.is_playing)
        self.stopped = self.stopped or not playing
        playhead = {"at": at, "was": self.previous}
        if self.keep_playhead:
            playhead["state"] = "left_to_user"
        elif abs(at - self.previous) <= EPS or not self.moved:
            playhead["state"] = "restored"
        else:
            playhead["state"] = "not_restored" if observed or self.refused else "unobserved"
            if self.refused:
                self.errors.append({"step": "playhead", "error": "RuntimeError"})
            if observed and not playing:
                self.parked = at
        if self.keep_transport:
            transport = "left_to_user"
        else:
            transport = "not_restored" if self.started and playing else "restored"
        states = {transport, playhead["state"]}
        restored = {"transport": transport, "playhead": playhead}
        if self.launch_was is not None:
            off = self.launch_off()
            launch = {"at": launch_position(song), "was": self.launch_was, "state": "restored"}
            if self.keep_launch:
                launch["state"] = "left_to_user"
            elif off:
                seen = observed or self.launch_error
                launch["state"] = "not_restored" if seen else "unobserved"
                if self.launch_error:
                    self.errors.append({"step": "launch_position", "error": self.launch_error})
            states.add(launch["state"])
            restored["launch_position"] = launch
        loop = "unchanged"
        if self.loop_set:
            loop = "restored" if song.loop else "not_restored"
        out = {**self.out, "restored": {**restored, "loop": loop}}
        if {"not_restored", "unobserved"} & {*states, loop}:
            out["status"] = "cleanup_failed"
        if self.errors:
            out["cleanup_errors"] = self.errors
        return out

    def finalize(self):
        """Stalled ticks past the task deadline, or a disconnect: everything back in one go. Only
        a readback that shows it back counts as restored."""
        if self.out is None:
            self.out = {"requested": {"start": self.start, "end": self.end}}
        noticed = []
        try:
            self.notice()
        except Exception as exc:  # noqa: BLE001 - the cleanup still runs
            noticed = [{"step": "readback", "error": type(exc).__name__}]
        self.errors = noticed + self.release()
        # A finalizer has no next tick to wait for Live's stop. Keep the reservation
        # and report what is still outstanding instead of seeking during playback.
        if self.ctx.song.is_playing:
            return self.report(observed=False)
        if self.launch_off():
            self.send_launch()
        if self.moved and not self.keep_playhead:
            try:
                self.send_playhead()
            except Exception as exc:  # noqa: BLE001 - reported with the readback
                self.errors.append({"step": "playhead", "error": type(exc).__name__})
        return self.report(observed=False)

    def notice(self):
        """What the user did since the last tick, before the finalizer writes anything."""
        song = self.ctx.song
        if self.phase == "restore":
            self.watch()
        elif self.phase == "seek" and song.is_playing:
            self.keep_transport = self.keep_playhead = True
        elif self.phase in ("seek", "start"):
            at = float(song.current_song_time)
            self.keep_playhead = self.moved and self.strayed(at, bool(song.is_playing))
        elif self.phase == "sample":
            at = float(song.current_song_time)
            self.keep_playhead = not song.is_playing or self.follows(at) is not None

    def unresolved(self):
        """The task's ``hold``, a readback only: True while something this call changed is not
        back. A playhead the user moved since, or a playback they started, is theirs."""
        song = self.ctx.song
        playing = bool(song.is_playing)
        if playing and self.started and not self.stopped and not self.keep_transport:
            return True
        self.stopped = self.stopped or not playing
        if self.loop_set:
            if not song.loop:
                return True
            self.loop_set = False  # seen back on: a later change is the user's
        if not self.moved or self.keep_playhead or playing:
            return False
        at = float(song.current_song_time)
        if abs(at - self.previous) <= EPS:
            return False
        if self.parked is None:  # the first look at the stopped playhead
            self.parked = at
        return abs(at - self.parked) <= EPS


class _Series:
    """Several ranges one after the other. Each is a whole ``_Run``: it puts the transport, the
    playhead and the loop back before the next one seeks, so stopping between two is always safe.
    The series ends at the first range that fails or that the user interrupted, and keeps the
    measurements made before it."""

    def __init__(self, make, spans):
        self.make, self.spans, self.done = make, list(spans), []
        self.run = make(*self.spans[0])

    def merge(self, out):
        out = {**out, "measurements": self.done}
        if out["status"] == "complete":
            out.pop("measurement", None)
            out.pop("requested", None)
        else:
            out["failed_section"] = len(self.done)
        return out

    def step(self):
        out = self.run.step()
        if out is None:
            return None
        if out["status"] != "complete":
            return self.merge(out)
        self.done.append({**out["requested"], **out["measurement"]})
        if len(self.done) == len(self.spans):
            return self.merge(out)
        back = out["restored"]
        if "left_to_user" in (back["transport"], back["playhead"]["state"]):
            why = {"code": "user_change", "message": "the transport was used between two sections"}
            return self.merge({**out, "status": "not_applied", "rejected": why})
        self.run = self.make(*self.spans[len(self.done)])
        return None

    def finalize(self):
        return self.merge({"status": "unknown", **self.run.finalize()})

    def unresolved(self):
        return self.run.unresolved()


def _spans(song, p, least):
    """``[(start, end, seconds)]`` of one range or of ``sections``, all checked before playing."""
    sections = p.get("sections")
    if sections is None:
        rows = [{"start": p.get("start"), "end": p.get("end")}]
    elif not isinstance(sections, list) or not 1 <= len(sections) <= MAX_SECTIONS:
        raise Invalid(f"'sections' must list 1..{MAX_SECTIONS} ranges")
    else:
        rows = sections
    last, out = float(song.song_length), []
    for n, row in enumerate(rows):
        where = "" if sections is None else f"sections[{n}]: "
        if not isinstance(row, dict):
            raise Invalid(f"{where}expected {{start, end}}")
        start = float(_number(row.get("start"), "start", 0.0))
        end = float(_number(row.get("end"), "end", 0.0))
        if end <= start:
            raise Invalid(f"{where}'end' must be after 'start'")
        if end > last + EPS:
            raise Invalid(f"{where}beat {end:g} is past the end of this song at beat {last:g}")
        seconds = (end - start) * 60.0 / float(song.tempo)
        if seconds > MAX_SECONDS:
            raise Invalid(
                f"{where}the range is {seconds:.1f} s at this tempo; at most {MAX_SECONDS:g} s"
            )
        if seconds < least * TICK_SECONDS:
            raise Invalid(
                f"{where}the range is {seconds:.2f} s, too short for {least} samples at about "
                f"{1 / TICK_SECONDS:g} a second"
            )
        out.append((start, end, seconds))
    total = sum(s for _a, _b, s in out)
    if total > MAX_TOTAL_SECONDS:
        raise Invalid(f"the sections play {total:.0f} s in all; at most {MAX_TOTAL_SECONDS:g} s")
    return out


def _run_time(seconds):
    return SEEK_WAIT + START_WAIT + seconds * 1.25 + START_WAIT + RESTORE_WAIT + 2.0


def meter_range(ctx, p, _t):
    song = ctx.song
    if getattr(song, "back_to_arranger", False):
        raise Refused("arrangement_overridden", "Session overrides Arrangement")
    play = "continue_playing" if launch_position(song) is None else "start_playing"
    state = require(ctx, "meter.range", ((song, play), (song, "current_song_time")))
    least = _index(p.get("min_samples", MIN_SAMPLES), "min_samples", MAX_MIN_SAMPLES + 1)
    if least < 2:
        raise Invalid(f"'min_samples' must be 2..{MAX_MIN_SAMPLES}")
    spans = _spans(song, p, least)
    tracks, skipped = _tracks(song, p)
    ctx.operations.check_transport()
    if _recording(song):
        raise Refused("recording_active", f"{_recording(song)[0]} is on; playing would record")
    if song.is_playing:
        raise Refused("transport_playing", "Live is playing; stop the transport first")

    def make(start, end, seconds):
        return _Run(ctx, dict(p), tracks, start, end, seconds, least)

    several = p.get("sections") is not None
    run = _Series(make, spans) if several else make(*spans[0])
    task = ctx.operations.start_task(
        "meter_range",
        run.step,
        timeout=sum(_run_time(s) for _a, _b, s in spans),
        finalize=run.finalize,
        hold=run.unresolved,
        limit=SECTIONS_TASK_LIMIT if several else TASK_LIMIT,
    )
    return {
        "operation": task,
        "units": UNITS,
        "tracks": [sel for sel, _t in tracks],
        "skipped": skipped,
        "seconds": sum(s for _a, _b, s in spans),
        "unverified": ["meter.range"] if state == "unverified" else [],
    }


METHODS = {"meter_range": (meter_range, WRITE, ())}
