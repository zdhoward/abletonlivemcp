"""Recording domain (batch 2): one bridge method ``record`` behind ``live_record``.

P-18 is unrun, so every action is ``unverified`` and member-gated. Turning a record switch ON is
always bounded: it needs ``length`` (beats, at most ``MAX_SECONDS`` at the current tempo), starts
playback if needed, and a step task (``operations.start_task``) restores the previous record
switches and play state once the song time has advanced ``length`` beats (or the wall-clock bound
passes). Turning a switch OFF is a plain write.

Cleanup is verified, not assumed: each restore step is reported, then the switch and play state
are read back. A step that raised or a readback that does not show the prior state makes the
task ``unknown`` (``cleanup_failed``), never ready, and the recording exclusion stays until a
fresh readback shows the prior state (or the Set changes).

Playback starts from Live's launch position (``Song.start_time``), not the playhead. When the two
differ, a recording from a stopped transport first moves the launch position to the playhead and
switches on only after a later tick has read both there; a first playing beat elsewhere ends it at
once (``wrong_start``). The launch position is put back afterwards unless the user changed it or
is playing or recording by then: it is never written under a running transport.

``Song.stop_playing`` may take a tick to show. A stop this call sent is written once and then read
back for up to ``STOP_WAIT``: the receipt and the launch position wait for it, a transport that
still runs by then is ``cleanup_failed``, and playback seen after the stop landed is the user's.

``Song.trigger_session_record`` is deliberately not exposed: a second trigger stops a running
recording, its start waits for launch quantization (so a beat count cannot bound it) and it
creates clips in whichever slot is selected. The bounded ``session_record`` switch covers the
same Session recording with a guard, an operation and a cleanup finalizer.
"""

from .core import Invalid
from .dom_common import WRITE, Refused, _number, require
from .dom_meter import launch_position

CAPABILITIES = {
    "record.session": ("unverified", "P-18 unrun: Song.session_record"),
    "record.arrangement": ("unverified", "P-18 unrun: Song.record_mode"),
    "record.overdub": ("unverified", "P-18 unrun: Song.arrangement_overdub"),
    "record.capture_midi": ("unverified", "P-18 unrun: Song.capture_midi/can_capture_midi"),
    "record.capture_scene": ("unverified", "P-18 unrun: Song.capture_and_insert_scene"),
}

SWITCHES = {
    "session_record": ("record.session", "session_record"),
    "arrangement_record": ("record.arrangement", "record_mode"),
    "overdub": ("record.overdub", "arrangement_overdub"),
}
MAX_SECONDS = 8.0
TASK_SLACK = 1.5
EPS = 1e-3
LAUNCH_WAIT = 1.0  # for the launch position to read back, before and after the recording
STOP_WAIT = 1.0  # for a stop this call sent to read back
START_SLACK = 1.0  # seconds of playback the first beat may be ahead of the elapsed time


def _state(song):
    return {
        "is_playing": song.is_playing,
        "current_song_time": song.current_song_time,
        **{key: getattr(song, attr, None) for key, (_cap, attr) in SWITCHES.items()},
    }


def _attempt(name, fn):
    """One cleanup step: ``{"step", "ok"}`` plus the exception type when it failed."""
    try:
        fn()
        return {"step": name, "ok": True}
    except Exception as exc:  # noqa: BLE001 - the next step still runs
        return {"step": name, "ok": False, "error": type(exc).__name__}


def _bounded(ctx, params, key, attribute, length):
    """Switch ``attribute`` on for ``length`` beats, then restore; returns the task snapshot."""
    song = ctx.song
    seconds = float(length) * 60.0 / float(song.tempo)
    if seconds > MAX_SECONDS:
        raise Invalid(
            f"'length' {length} beats is {seconds:.1f} s at this tempo; at most {MAX_SECONDS} s"
        )
    # One bounded recording at a time: a second one would snapshot the first one's switches as
    # "before" and restore them to on after the first had turned them off.
    active = ctx.operations.blocking_task("record:")
    if active is not None:
        raise Refused(
            "recording_active",
            f"a bounded recording is still running or its cleanup is unconfirmed (operation "
            f"{active}); poll it, and turn the switch off / stop the transport if it stays on",
        )
    ctx.operations.check_transport()
    before = {"was_playing": song.is_playing, attribute: getattr(song, attribute)}
    start = song.current_song_time
    now = ctx.operations.now
    launch_was = None if before["was_playing"] else launch_position(song)
    aligned = launch_was is None or abs(launch_was - start) <= EPS
    st = {"began": None, "played": False, "moved": False, "deadline": now() + LAUNCH_WAIT}
    st["out"] = None  # the result, while the stop and the launch position are read back
    st["stopping"] = None  # the cleanup row of a stop this call sent that still reads as playing
    switches = {attr: getattr(song, attr, None) for _cap, attr in SWITCHES.values()}
    armed = [attr for attr, on in switches.items() if on]

    def recording():
        """The take itself: from the switch going on until its result. Launching and stopping
        clips belong to it; before and after, they would start what the task is not watching."""
        return st["began"] is not None and st["out"] is None

    def user_recording():
        """A record switch that was off at the call is on: the user's, not ours to move."""
        return any(getattr(song, attr, False) for attr in switches if attr not in armed)

    def begin():
        """The recording itself; from here on the switch and transport are ours to restore."""
        st["began"] = now()
        setattr(song, attribute, True)
        if not song.is_playing:
            song.start_playing()

    def send_launch_back():
        """Write the launch position back unless the user set another or took the transport
        over; its report row."""
        row = {"was": launch_was, "at": launch_position(song), "state": "restored"}
        moved = row["at"] is not None and all(abs(row["at"] - b) > EPS for b in (start, launch_was))
        playing = bool(song.is_playing)
        if moved or user_recording() or (playing and st["stopping"] is None):
            row["state"] = "left_to_user"
        elif playing:  # our own stop has not landed: nothing is written under a running transport
            row["state"] = "not_restored"
        elif row["at"] is None or abs(row["at"] - launch_was) > EPS:
            try:
                song.start_time = launch_was
            except Exception as exc:  # noqa: BLE001 - reported, tried again on the next tick
                row["error"] = type(exc).__name__
            row["at"] = launch_position(song)
            if row["at"] is None or abs(row["at"] - launch_was) > EPS:
                row["state"] = "not_restored"
        return row

    def stop_unseen():
        """Read a stop this call sent back once, into the receipt; True while it has not landed.
        The stop itself is never sent again."""
        row, out = st["stopping"], st["out"]
        if row is None:
            return False
        playing = bool(song.is_playing)
        row["observed"] = out["restored"]["is_playing"] = playing
        row["restored"] = not playing
        if not playing:
            out["recorded_beats"] = max(0.0, song.current_song_time - start)
            st["stopping"] = None  # from here on a running transport is the user's
        return playing

    def settle():
        """One tick of the stop's and the launch position's readback, then the result."""
        out = st["out"]
        if st["stopping"] is not None:
            if stop_unseen():
                if now() < st["deadline"]:
                    return None
                out["status"] = "cleanup_failed"  # still running: unknown, the exclusion stays
                if st["moved"]:
                    out["launch_position"] = send_launch_back()
                return out
            st["deadline"] = now() + LAUNCH_WAIT
        if not st["moved"]:
            return out
        row = out["launch_position"] = send_launch_back()
        if row["state"] == "not_restored":
            if now() < st["deadline"]:
                return None
            out["status"] = "cleanup_failed"
        return out

    def close(out):
        """End with ``out``; a delayed stop and the launch position get a few ticks to read
        back."""
        waits = STOP_WAIT if st["stopping"] is not None else LAUNCH_WAIT
        st["out"], st["deadline"] = out, now() + waits
        return settle()

    def finalize():
        """Timeout, step error or disconnect: everything back in one go."""
        out = st["out"] if st["out"] is not None else restore() if st["began"] is not None else {}
        st["out"] = out
        if stop_unseen():  # no tick left to wait for it
            out["status"] = "cleanup_failed"
        if st["moved"]:
            out["launch_position"] = send_launch_back()
            if out["launch_position"]["state"] == "not_restored":
                out["status"] = "cleanup_failed"
        return out

    def unrestored():
        """Readback: the switch and play state are not back where this call found them."""
        if st["began"] is None:
            return False
        if getattr(song, attribute) != before[attribute]:
            return True
        return not before["was_playing"] and bool(song.is_playing)

    def restore():
        # Independent steps: a failing switch restore must never skip stopping the transport.
        steps = [(attribute, lambda: setattr(song, attribute, before[attribute]))]
        if not before["was_playing"]:
            # Already stopped by the user: another stop could move the playhead.
            steps.append(("stop_playing", lambda: song.is_playing and song.stop_playing()))
        cleanup = [_attempt(name, fn) for name, fn in steps]
        readback = {}
        for key, read in (
            (attribute, lambda: getattr(song, attribute)),
            ("is_playing", lambda: song.is_playing),
            ("recorded_beats", lambda: max(0.0, song.current_song_time - start)),
        ):
            try:
                readback[key] = read()
            except Exception as exc:  # noqa: BLE001 - reported, never raised from cleanup
                readback[key] = f"unreadable: {type(exc).__name__}"
        # Per step: what it should have left and what the readback shows.
        reads = {attribute: (attribute, before[attribute]), "stop_playing": ("is_playing", False)}
        for row in cleanup:
            key, expected = reads[row["step"]]
            row["observed"] = readback[key]
            row["restored"] = row["ok"] and readback[key] == expected
        stop = cleanup[-1] if not before["was_playing"] else None
        if stop is not None and stop["ok"] and stop["observed"] is True:
            st["stopping"] = stop  # sent, not shown yet: read back on the next ticks
        restored = all(row["restored"] for row in cleanup if row is not st["stopping"])
        out = {
            "recorded_beats": readback.pop("recorded_beats"),
            "cleanup": cleanup,
            "restored": readback,
        }
        if not restored:
            out["status"] = "cleanup_failed"  # unknown, and the exclusion stays (hold)
        return out

    def rejected(code, message):
        return {"status": "not_applied", "rejected": {"code": code, "message": message}}

    def arm():
        """Before the recording: wait for both positions, then switch on."""
        at, launch = float(song.current_song_time), launch_position(song)
        changed = any(getattr(song, attr, None) != was for attr, was in switches.items())
        if song.is_playing or changed:
            return close(rejected("transport_changed", "playback or recording was changed"))
        if abs(at - start) > EPS:
            return close(rejected("playhead_moved", f"the playhead was moved to beat {at:g}"))
        if launch is None or abs(launch - start) > EPS:
            if now() < st["deadline"]:
                return None
            return close(
                rejected("wrong_launch_position", f"Live would not record from beat {start:g}")
            )
        try:
            ctx.safety.check_policy("record", params)
        except Refused as exc:  # the write policy changed since the call
            return close(rejected(f"refused:{exc.code}", exc.message))
        begin()
        return None

    def wrong_start(at):
        """The first playing beat is not where the recording was meant to start."""
        if launch_was is None:
            return False
        most = start + (now() - st["began"] + START_SLACK) * float(song.tempo) / 60.0
        places = [at]
        if song.loop:
            # Playback wraps only when it began before the loop end; from there on Live plays
            # past it, so a beat inside the loop is Live's own start, not a wrap.
            first, span = float(song.loop_start), float(song.loop_length)
            if start + EPS < first + span and at >= first - EPS:
                places.append(at + span)
        return not any(start - EPS <= place <= most for place in places)

    def step():
        if st["out"] is not None:
            return settle()
        if st["began"] is None:
            return arm()
        at, playing = float(song.current_song_time), bool(song.is_playing)
        if playing and not st["played"] and not getattr(song, "is_counting_in", False):
            if wrong_start(at):
                out = restore()
                out["rejected"] = {
                    "code": "wrong_start",
                    "message": f"recording started at beat {at:g}, not {start:g}",
                }
                if "status" not in out:  # something may have been recorded there
                    out.update(status="unknown", code="wrong_start")
                return close(out)
            st["played"] = True
        stopped = st["played"] and not playing  # by the user: nothing more to wait for
        if stopped or at - start >= length or now() - st["began"] >= seconds + 0.5:
            return close(restore())
        return None

    # The task exists before the first write: a full ring refuses with nothing applied, and a
    # failing write below still leaves the restore step scheduled.
    # The finalizer: a late tick (timeout), a step error or a script disconnect still turns
    # recording off and stops a transport this call started.
    task = ctx.operations.start_task(
        f"record:{key}",
        step,
        timeout=seconds + TASK_SLACK + STOP_WAIT + (0.0 if aligned else 2 * LAUNCH_WAIT),
        finalize=finalize,
        hold=unrestored,
        limit=MAX_SECONDS + TASK_SLACK + STOP_WAIT + 2 * LAUNCH_WAIT,
        controls=recording,
    )
    if aligned:
        begin()
    else:
        st["moved"] = True
        song.start_time = start
    return {"operation": task}


def record(ctx, p, _t):
    song = ctx.song
    action = p.get("action")
    value = p.get("value")
    if action in SWITCHES:
        capability, attribute = SWITCHES[action]
        if not isinstance(value, bool):
            raise Invalid(f"'{action}' needs 'value': true or false")
        state = require(ctx, capability, ((song, attribute),))
        if value:
            length = _number(p.get("length"), "length", 0.0, exclusive=True)
            out = _bounded(ctx, dict(p), action, attribute, length)
        else:
            setattr(song, attribute, False)
            out = {}
    elif action == "capture_midi":
        state = require(ctx, "record.capture_midi", ((song, "capture_midi"),))
        destination = p.get("destination", 0)
        if destination not in (0, 1, 2) or isinstance(destination, bool):
            raise Invalid("'destination' must be 0 (auto), 1 (session) or 2 (arrangement)")
        if not getattr(song, "can_capture_midi", False):
            raise Refused("nothing_to_capture", "Live has no recent MIDI input to capture")
        # Capturing into a stopped Set can set the tempo and start playback.
        ctx.operations.check_transport(recording=True)
        song.capture_midi(destination)
        out = {}
    elif action == "capture_and_insert_scene":
        state = require(ctx, "record.capture_scene", ((song, "capture_and_insert_scene"),))
        before = len(song.scenes)
        # It captures what plays into a new scene and relaunches it: a take control, like a launch.
        ctx.operations.check_transport(recording=True)
        song.capture_and_insert_scene()
        out = {"scenes_added": len(song.scenes) - before}
    else:
        actions = [*SWITCHES, "capture_midi", "capture_and_insert_scene"]
        raise Invalid(f"'action' must be one of {actions}")
    return {
        "action": action,
        "unverified": [action] if state == "unverified" else [],
        **out,
        "state": _state(song),
    }


METHODS = {"record": (record, WRITE, ())}
