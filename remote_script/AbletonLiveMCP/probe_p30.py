"""P-30: does track automation written by a Session copy survive under an existing clip?

Behavioural probe (write). Live returns no envelope for an Arrangement clip (P-10), but copying a
Session clip with a volume envelope writes track automation. Each track below starts with an
8-beat Session clip whose volume steps 0.2 then 0.6, copied to beats 4-12:

- ``copy``: onto empty timeline (control);
- ``deleted``: as ``copy``, then the copied clip is deleted;
- ``restored``: over a 16-beat clip at 0 that was first copied to beat 64, then that parked copy
  is duplicated back to beat 0 and the parked one deleted.

Live applies automation on a later display tick, so the values cannot be read here. The tracks are
left in the (disposable) Set on purpose, outside ``scratch``: set the playhead to 2, 6, 10 and 14
and read each track's volume through the MCP tools.
"""

from .dom_common import WRITE

PROBE_ID = "P-30"
KIND = WRITE

VALUES = (0.2, 0.6)


def _clips(track):
    return [
        [c.name, c.start_time, c.end_time, len(c.get_notes_extended(0, 128, 0.0, 64.0))]
        for c in sorted(track.arrangement_clips, key=lambda c: c.start_time)
    ]


def run(ctx, scratch):
    song, out = ctx.song, {}
    for name in ("copy", "deleted", "restored"):
        song.create_midi_track(len(song.tracks))
        track = list(song.tracks)[-1]
        track.name = "P-30 " + name
        song_clip = None
        if name == "restored":
            track.create_midi_clip(0.0, 16.0)
            song_clip = track.arrangement_clips[0]
            song_clip.name = "original"
            from Live.Clip import MidiNoteSpecification as Note

            song_clip.add_new_notes(
                tuple(Note(pitch=60, start_time=float(i), duration=0.5) for i in range(16))
            )
            track.duplicate_clip_to_arrangement(song_clip, 64.0)
        slot = track.clip_slots[0]
        slot.create_clip(8.0)
        slot.clip.name = "envelope"
        env = slot.clip.create_automation_envelope(track.mixer_device.volume)
        for i, value in enumerate(VALUES):
            env.insert_step(4.0 * i, 4.0, value)
        track.duplicate_clip_to_arrangement(slot.clip, 4.0)
        steps = [_clips(track)]
        if name == "deleted":
            track.delete_clip(track.arrangement_clips[0])
        if name == "restored":
            parked = [c for c in track.arrangement_clips if c.start_time == 64.0][0]
            track.duplicate_clip_to_arrangement(parked, 0.0)
            steps.append(_clips(track))
            track.delete_clip([c for c in track.arrangement_clips if c.start_time == 64.0][0])
        steps.append(_clips(track))
        out[name] = {
            "clips": steps,
            "automation_state": int(track.mixer_device.volume.automation_state),
        }
    return {"verdict": "gated", "tracks": out, "next": "read volumes at beats 2, 6, 10, 14"}
