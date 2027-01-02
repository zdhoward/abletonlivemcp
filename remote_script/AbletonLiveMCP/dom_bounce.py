"""Bouncing: ``bounce`` records a beat range of Main and/or single tracks into audio files.

Live gives scripts no export. It can record its own output, so the range is played once in real
time into temporary audio tracks at the end of the Set: Main through the input "Resampling", a
track through its own output after the mixer. The run is the checked one of ``meter_range``
(``dom_meter._Run``: seek, play, watch, stop, put back). Recording starts a moment before the range
and ends after it. Afterwards the temporary tracks are deleted, and the recorded files stay where
Live put them. The result says which seconds of each file are the range; the host cuts them out.

Only the temporary tracks are armed. A track armed by the user would record as well, so that
refuses first. A controller's implicit arm follows the selection, which is one of ours meanwhile.
"""

from .core import Invalid
from .dom_autorecord import (
    ARM_SECONDS,
    LATE_SECONDS,
    LEAD_SECONDS,
    _armed,
    _clip_counts,
    check_recordable,
)
from .dom_common import WRITE, _number, _same, owner_node, position_of, require
from .dom_meter import EPS, SEEK_WAIT, TASK_LIMIT, _recording, _Run, _run_time

CAPABILITIES = {
    "bounce.record": ("supported", "Arrangement Record into temporary audio tracks"),
}

MAX_SECONDS = 600.0
MAX_STEMS = 15
TAIL_SECONDS = 0.5  # recorded past ``end``
MONITOR_OFF = 2
MAIN = "master"
RESAMPLING = "Resampling"
TAP = "Post Mixer"


def _source(lane, track, song):
    """The input of ``lane`` that carries ``track``, or ``None`` while Live does not offer it."""
    types = list(lane.available_input_routing_types)
    if _same(track, song.master_track):
        found = [x for x in types if x.display_name == RESAMPLING]
    else:
        found = [x for x in types if _same(getattr(x, "attached_object", None), track)]
    return found[0] if len(found) == 1 else None


def _add_lane(song, track):
    song.create_audio_track(-1)
    lane = song.tracks[len(song.tracks) - 1]
    try:
        lane.name = f"Bounce {track.name}"[:120]
        lane.current_monitoring_state = MONITOR_OFF
    except Exception:
        song.delete_track(position_of(song.tracks, lane))
        raise
    return lane


def _route(song, lane, track):
    """Connect ``lane`` to ``track``. False: Live fills a new track's input lists a bit later."""
    source = _source(lane, track, song)
    if source is None:
        return False
    if lane.input_routing_type != source:
        lane.input_routing_type = source
    if _same(track, song.master_track):
        return True
    taps = [c for c in lane.available_input_routing_channels if c.display_name == TAP]
    if len(taps) != 1:
        return False
    lane.input_routing_channel = taps[0]
    return True


class _Bounce(_Run):
    METHOD = "bounce"

    def __init__(self, ctx, params, sources, start, end):
        song = ctx.song
        per_second = float(song.tempo) / 60.0
        self.lead = min(start, LEAD_SECONDS * per_second)
        stop = end + TAIL_SECONDS * per_second
        super().__init__(
            ctx, params, [], start - self.lead, stop, (stop - start + self.lead) / per_second, 0
        )
        self.sources, self.first, self.last_beat = sources, start, end
        self.from_start = self.lead < LEAD_SECONDS * per_second / 2  # no room to switch on late
        self.lanes, self.files, self.unrouted = [], [], []
        self.armed = self.seen = self.cleaned = False
        self.selected = song.view.selected_track
        self.clips = _clip_counts(song)

    def prepare(self):
        """The temporary tracks, inside the call; nothing plays yet."""
        song = self.ctx.song
        try:
            for _sel, track in self.sources:
                self.lanes.append(_add_lane(song, track))
            self.unrouted = [(lane, src[1]) for lane, src in zip(self.lanes, self.sources)]  # noqa: B905
            song.view.selected_track = self.lanes[0]
        except Exception:
            self.remove_lanes()
            raise

    def recording(self):
        active = _recording(self.ctx.song)
        return [name for name in active if not (self.armed and name == "record_mode")]

    def strangers(self, song):
        """Armed tracks that are not ours."""
        return [t for t in _armed(song) if not any(_same(t, lane) for lane in self.lanes)]

    def record(self, song):
        self.armed = True
        song.record_mode = True

    def tick_seek(self):
        song = self.ctx.song
        if not (self.moved or song.is_playing or self.recording()):
            self.policy()
            self.unrouted = [x for x in self.unrouted if not _route(song, *x)]
            if self.unrouted:
                if self.late():
                    names = ", ".join(repr(track.name) for _lane, track in self.unrouted)
                    return self.reject("no_input", f"Live offers no recording input for {names}")
                return None
            for lane in self.lanes:
                if not lane.arm:
                    lane.arm = True
            found = self.strangers(song)
            if found or not all(lane.arm for lane in self.lanes):
                if self.late():
                    names = ", ".join(repr(t.name) for t in found) or "a temporary track"
                    return self.reject("track_armed", f"wrong arm state of {names}")
                return None
            self.enter("seek", SEEK_WAIT)
        elif self.moved and self.from_start and not self.armed:
            at = float(song.current_song_time)
            if abs(at - self.start) <= EPS and not song.is_playing:
                self.record(song)
        return super().tick_seek()

    def take(self, at):
        song = self.ctx.song
        if not self.armed:
            self.policy()
            if self.strangers(song):
                if at <= self.start + ARM_SECONDS * float(song.tempo) / 60.0:
                    return None
                return self.reject("track_armed", "another track stays armed")
            self.record(song)
            return None
        if self.strangers(song):
            return self.reject("track_armed", "a track was armed during the bounce")
        if song.record_mode:
            self.seen = True
        elif self.seen:
            return self.reject("recording_stopped", f"recording was turned off near {at:g}")
        elif at > self.first + LATE_SECONDS * float(song.tempo) / 60.0:
            return self.reject("not_recording", "Live did not turn recording on in time")
        return None

    def finish(self):
        if not self.seen:
            return self.reject("not_recording", "Live did not turn recording on in time")
        return self.close({"status": "complete"})

    def close(self, out):
        super().close(out)
        self.out["requested"] = {"start": self.first, "end": self.last_beat}

    def release(self):
        errors = []
        try:
            if self.armed:
                self.ctx.song.record_mode = False
        except Exception as exc:  # noqa: BLE001 - playback is still stopped
            errors.append({"step": "record_mode", "error": type(exc).__name__})
        return errors + super().release()

    def settle(self):
        song = self.ctx.song
        if not self.late() and ((self.armed and song.record_mode) or song.is_playing):
            self.watch()
            return None
        return super().settle()

    # ---- the recorded files -------------------------------------------------------------
    def row(self, sel, track, lane):
        """Where the range lies in the file this lane recorded."""
        out = {"track": sel, "name": track.name}
        found = [
            c
            for c in lane.arrangement_clips
            if c.start_time <= self.first + EPS and c.end_time >= self.last_beat - EPS
        ]
        if len(found) != 1:
            return {**out, "error": f"{len(lane.arrangement_clips)} clips, none over the range"}
        clip = found[0]

        def seconds(beat):
            at = clip.start_marker + beat - clip.start_time
            if clip.warping:
                return float(clip.beat_to_sample_time(at)) / float(clip.sample_rate)
            return float(clip.start_marker) + (beat - clip.start_time) * 60.0 / float(
                self.ctx.song.tempo
            )

        return {
            **out,
            "file": clip.file_path,
            "warped": bool(clip.warping),
            "from": seconds(self.first),
            "to": seconds(self.last_beat),
            "sample_rate": clip.sample_rate,
        }

    def collect(self):
        for (sel, track), lane in zip(self.sources, self.lanes):  # noqa: B905
            try:
                self.files.append(self.row(sel, track, lane))
            except Exception as exc:  # noqa: BLE001 - the other files still count
                text = f"{type(exc).__name__}: {exc}"[:200]
                self.files.append({"track": sel, "error": text})

    def remove_lanes(self):
        song, left = self.ctx.song, []
        for lane in reversed(self.lanes):
            try:
                song.delete_track(position_of(song.tracks, lane))
            except Exception:  # noqa: BLE001 - reported, and the others still go
                left.append(lane)
        self.lanes = left

    def clean_up(self):
        if self.cleaned:
            return
        self.cleaned = True
        song = self.ctx.song
        if self.out.get("status") == "complete":
            self.collect()
        ours = any(_same(song.view.selected_track, lane) for lane in self.lanes)
        self.remove_lanes()
        if ours:
            try:
                song.view.selected_track = self.selected
            except Exception as exc:  # noqa: BLE001 - reported
                self.errors.append({"step": "selection", "error": type(exc).__name__})

    def report(self, observed=True):
        song = self.ctx.song
        if not (song.is_playing and self.started and not self.keep_transport):
            self.clean_up()
        out = super().report(observed)
        out.pop("sample_count", None)
        out["files"] = self.files
        if self.lanes:
            out["temporary_tracks_left"] = len(self.lanes)
            out["status"] = "cleanup_failed"
        elif out["status"] == "complete":
            if any("error" in row for row in self.files):
                out.update(status="unknown", code="recording_incomplete")
            elif _clip_counts(song) != self.clips:
                out.update(status="unknown", code="clips_changed")
        return out

    def unresolved(self):
        return bool(self.armed and self.ctx.song.record_mode) or super().unresolved()


def bounce(ctx, p, _t):
    """``start``, ``end`` in beats; ``tracks``: selectors, ``"master"`` for Main (the default)."""
    song = ctx.song
    members = ((song, "record_mode"), (song, "create_audio_track"), (song, "start_playing"))
    require(ctx, "bounce.record", members)
    start = float(_number(p.get("start"), "start", 0.0))
    end = float(_number(p.get("end"), "end", 0.0))
    if end <= start:
        raise Invalid("'end' must be after 'start'")
    if end > float(song.song_length) + EPS:
        raise Invalid(f"beat {end:g} is past the end of this song at beat {song.song_length:g}")
    seconds = (end - start) * 60.0 / float(song.tempo)
    if seconds > MAX_SECONDS:
        raise Invalid(f"the range is {seconds:.0f} s at this tempo; at most {MAX_SECONDS:g} s")
    wanted = p.get("tracks") or [MAIN]
    if not isinstance(wanted, list) or len(wanted) > MAX_STEMS + 1:
        raise Invalid(f"'tracks' must list at most {MAX_STEMS + 1} tracks")
    sources = []
    for sel in wanted:
        track = owner_node(song, sel)[1]
        if any(_same(track, known) for _s, known in sources):
            raise Invalid(f"track {sel!r} is listed twice")
        if not getattr(track, "has_audio_output", True):
            raise Invalid(f"track {sel!r} has no audio output")
        sources.append((sel, track))
    check_recordable(ctx)
    run = _Bounce(ctx, dict(p), sources, start, end)
    if run.from_start and int(getattr(song, "count_in_duration", 0)):
        raise Invalid("a range at the song's start needs Live's count-in off")
    run.prepare()
    try:
        task = ctx.operations.start_task(
            "bounce",
            run.step,
            timeout=_run_time(run.play_limit) + SEEK_WAIT,
            finalize=run.finalize,
            hold=run.unresolved,
            limit=max(TASK_LIMIT, MAX_SECONDS * 1.5),
        )
    except Exception:
        run.remove_lanes()
        raise
    return {"operation": task, "tracks": [s for s, _t in sources], "seconds": seconds}


METHODS = {"bounce": (bounce, WRITE, ())}
