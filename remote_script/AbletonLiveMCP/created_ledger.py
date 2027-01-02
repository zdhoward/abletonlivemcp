"""What this server created in the open Set, and whether anyone has changed it since.

Deleting normally needs a person to confirm. An object made here, still holding only what this
server put in it, is nobody's work: ``live_delete`` may remove it without the form (the local
``delete`` permission still applies). Two kinds qualify: MIDI clips, and regular tracks with no
device whose every clip qualifies too.

The gate (``handlers.make_dispatch``) calls ``before`` and ``after`` around each write. An entry
whose object reads differently from its last print is dropped for good, so one change by a person
brings the form back. Whatever cannot be read, or cannot be seen through Live's API, counts as
changed: clip envelopes, and automation on the clip's track (an arrangement clip takes the
automation under it along). Devices disqualify a track because a plug-in's own state is invisible.
Not visible either: MPE expression drawn into a clip's existing notes.

Entries live in memory for one safety generation; the oldest is dropped past ``MAX_ENTRIES``.
"""

from .core import log_failure
from .dom_common import Refused, _add_delete_dependencies, _same, peek

CLIP, TRACK = "clip", "track"
MAX_ENTRIES = 512
MAX_PARAMETERS = 4096  # automation scan per track; past it the answer is "unknown"
LAUNCH_FIELDS = (3, 4)  # start_time and end_time in CONTENT: launching a Session clip moves them
MIXER = ("volume", "panning", "track_activator")
TRACK_FIELDS = ("name", "color_index", "mute", "current_monitoring_state", "has_midi_input")
ROUTES = (
    "input_routing_type", "input_routing_channel", "output_routing_type", "output_routing_channel",
)  # fmt: skip

_BOOK = {"generation": None, "entries": []}


def _entries(ctx):
    if _BOOK["generation"] != ctx.safety.generation:
        _BOOK["generation"], _BOOK["entries"] = ctx.safety.generation, []
    return _BOOK["entries"]


def add(ctx, kind, obj, track=None):
    """Remember ``obj``, just created. ``after`` prints it once the whole write has ended."""
    entries = _entries(ctx)
    entries.append({"kind": kind, "obj": obj, "track": track, "print": None, "new": True})
    del entries[:-MAX_ENTRIES]


def _clip_print(clip):
    from .arrangement_rollback import _content  # noqa: PLC0415 - it imports the clip module

    fields, notes = _content(clip)
    if not peek(clip, "is_arrangement_clip", False):
        fields = tuple(None if i in LAUNCH_FIELDS else v for i, v in enumerate(fields))
    return fields, notes


def _track_print(track):
    mixer = track.mixer_device
    values = [getattr(mixer, name).value for name in MIXER] + [s.value for s in mixer.sends]
    routes = [str(peek(peek(track, name), "display_name")) for name in ROUTES]
    fields = [getattr(track, name) for name in TRACK_FIELDS]
    return fields, values, peek(mixer, "crossfade_assign"), routes, peek(track, "group_track")


def _print(entry):
    return (_clip_print if entry["kind"] == CLIP else _track_print)(entry["obj"])


def _unchanged(entry):
    try:
        return entry["print"] is not None and _print(entry) == entry["print"]
    except Exception:  # noqa: BLE001 - gone or unreadable: not ours to delete
        return False


def _touched_objects(targets):
    for value in targets.values():
        for resolved in value if isinstance(value, list) else [value]:
            for node in resolved.path:
                yield node[1]


def before(ctx, targets):
    """The entries this write is about to touch. One already changed by someone is dropped."""
    entries = _entries(ctx)
    if not entries:
        return []
    objects = list(_touched_objects(targets))
    kept, changed = [], []
    for entry in entries:
        if any(_same(entry["obj"], o) for o in objects):
            (kept if _unchanged(entry) else changed).append(entry)
    entries[:] = [e for e in entries if not any(e is c for c in changed)]
    return kept


def after(ctx, touched):
    """Print again what this write touched or created. Never raises: the write happened."""
    entries = _entries(ctx)
    for entry in entries:
        if entry.pop("new", False) or any(entry is t for t in touched):
            try:
                entry["print"] = _print(entry)
            except Exception:  # noqa: BLE001 - deleted by this write, or unreadable
                entry["print"] = None
    entries[:] = [e for e in entries if e["print"] is not None]


def _automated(track):
    """Whether any mixer or device parameter of ``track`` has automation (or it cannot be told)."""
    mixer = track.mixer_device
    parameters = [getattr(mixer, name) for name in MIXER] + list(mixer.sends)
    devices = list(track.devices)
    while devices:
        device = devices.pop()
        parameters.extend(device.parameters)
        for chain in peek(device, "chains", ()) or ():
            devices.extend(chain.devices)
        if len(parameters) + len(devices) > MAX_PARAMETERS:
            return True
    return any(p.automation_state != 0 for p in parameters)


def _entry(ctx, kind, obj):
    return next((e for e in _entries(ctx) if e["kind"] == kind and _same(e["obj"], obj)), None)


def _own_clip(ctx, clip, track):
    entry = _entry(ctx, CLIP, clip)
    if entry is None or not _same(entry["track"], track) or not _unchanged(entry):
        return False
    if clip.has_envelopes:
        return False
    return not (clip.is_arrangement_clip and _automated(track))


def _own_track(ctx, track):
    entry = _entry(ctx, TRACK, track)
    if entry is None or not _unchanged(entry):
        return False
    if len(track.devices) or len(track.take_lanes) or _automated(track):
        return False
    row = {}
    _add_delete_dependencies(ctx.song, [(row, track)])
    clips = [s.clip for s in track.clip_slots if s.has_clip] + list(track.arrangement_clips)
    return not row["dependency_count"] and all(_own_clip(ctx, clip, track) for clip in clips)


def own(ctx, nodes):
    """Whether the object at the end of a reference path was made here and nobody changed it."""
    kind, obj = nodes[-1][0], nodes[-1][1]
    try:
        if kind in ("clip", "arr_clip"):
            on_lane = any(node[0] == "take_lane" for node in nodes)
            return nodes[0][0] == "track" and not on_lane and _own_clip(ctx, obj, nodes[0][1])
        return kind == "track" and _own_track(ctx, obj)
    except Exception as exc:  # noqa: BLE001 - uncertain means a person decides
        log_failure("created ledger", exc)
        return False


def require_own(ctx, p, resolved):
    """The write's own check when no person confirmed it (``only_created``)."""
    if p.get("only_created"):
        bad = [i for i, r in enumerate(resolved) if not own(ctx, r.path)]
        if bad:
            raise Refused("target_changed", f"targets {bad} changed since they were created")
