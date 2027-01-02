"""Tracks domain (batch 2): read tracks/returns/master, batch create, batch set (state, routing),
mixer (dB by bisection inside one call, P-06) and the structural routes ``delete_tracks`` /
``duplicate_tracks`` behind the public ``live_delete``/``live_duplicate`` facades.

``tracks``, ``create_track``, ``set_track_name`` and ``set_track_color`` stay as internal bridge
methods (``server._row``, the browser tools and older tests use them); no public tool maps 1:1.

Evidence: P-06 go (mixer values, dB bisection, crossfade 0/1/2, activator); P-05 partial
(``delete_track`` removes but its undo did not restore the fixture; ``delete_return_track`` and
duplicates worked). P-17 routing is unrun: routing writes are ``unverified`` and only accept a
``display_name`` listed in the track's own ``available_*`` lists (allowlist).
"""

import math
import re

from . import created_ledger
from .core import Invalid, Refused, log_failure
from .dom_common import (
    BATCH_LIMIT,
    DEPENDENT_LIMIT,
    LIST_LIMIT,
    READ,
    SAMPLE_LIMIT,
    WRITE,
    _index,
    _number,
    _same,
    attached_position,
    for_deletion,
    labelled_positions,
    owner_node,
    position_of,
    read_after,
    require,
    routable_tracks,
    route_category,
    route_dependents,
    routed_positions,
    run_writes,
)
from .dom_common import peek as _get

# safety.ANY_KIND; importing it from .safety is circular (safety imports every dom_* first).
ANY_KIND = "any"

CAPABILITIES = {
    "track.routing": ("unverified", "P-17 unrun: allowlisted display_name writes only"),
    "track.monitoring": ("supported", "current_monitoring_state in P-01 inventory"),
    "track.fold": ("unverified", "fold_state on group tracks; final proof decides"),
    "mixer.db": ("supported", "P-06: bisection over str_for_value, -6 dB -> -5.992 dB"),
    "mixer.crossfade": ("supported", "P-06: crossfade_assign 0/1/2 written and read back"),
    "mixer.master": ("supported", "P-06: master crossfader/cue_volume ranges read"),
    "track.delete": ("supported", "deletes on 12.2 and 12.4.17; undo may not restore it (P-05)"),
    "track.duplicate": ("unverified", "P-05: shape known; final proof decides"),
    "track.group_from_seed": ("unverified", "group membership of new tracks unproven"),
}

INCLUDES = ("mixer", "devices", "slots", "routing", "meters", "groups", "diagnostics")
MONITORING = {"in": 0, "auto": 1, "off": 2}
CROSSFADE = {"A": 0, "none": 1, "B": 2}
DB_TOLERANCE = 0.05
BISECT_STEPS = 16
SLOT_LIMIT = 64
ROUTING_LIMIT = 32
EVIDENCE_TEXT, EVIDENCE_TRACKS = 120, 8  # bounds of one output's routing evidence
FOREIGN_CATEGORIES = ("external", "rewire", "resampling")  # not a track of this Set
MAIN_LABELS = ("master", "main")
_DB = re.compile(r"^\s*(-?inf|-?\d+(?:\.\d+)?)\s*dB\s*$")


# ---- legacy internal methods ----------------------------------------------------------------


def tracks(ctx, _p):
    return [
        {
            "index": i,
            "ref": ctx.safety.issue(("track", t, {})),
            "name": t.name,
            "color_index": getattr(t, "color_index", None),
            "has_midi_input": t.has_midi_input,
            "devices": [{"name": d.name, "class_name": d.class_name} for d in t.devices],
        }
        for i, t in enumerate(ctx.song.tracks)
    ]


def create_track(ctx, p, _t):
    song = ctx.song
    kind = p.get("kind")
    index = p.get("index", -1)
    if index != -1 or isinstance(index, bool):  # -1 appends
        index = _index(index, "index", len(song.tracks) + 1)
    if kind == "midi":
        song.create_midi_track(index)
    elif kind == "audio":
        song.create_audio_track(index)
    else:
        raise Invalid("'kind' must be 'midi' or 'audio'")
    made = song.tracks[len(song.tracks) - 1 if index == -1 else index]
    created_ledger.add(ctx, created_ledger.TRACK, made)
    return {"track_count": len(song.tracks)}


def set_track_name(_ctx, p, t):
    track = t["track"].obj
    track.name = _name(p["name"], "set_track_name")
    return {"name": track.name}


def set_track_color(_ctx, p, t):
    track = t["track"].obj
    track.color_index = _color(p["color_index"], "set_track_color")
    return {"color_index": track.color_index}


# ---- dB conversion (P-06) -------------------------------------------------------------------


def parse_db(text):
    """``"-5.992 dB"`` -> -5.992, ``"-inf dB"`` -> -inf; None when it is not a dB display."""
    match = _DB.match(str(text))
    if not match:
        return None
    return float(match.group(1).replace("inf", "Infinity"))


class _Budget:
    """Display conversions per request (``SAMPLE_LIMIT``): bounded main-thread work."""

    def __init__(self):
        self.left = SAMPLE_LIMIT

    def display(self, param, value):
        if self.left <= 0:
            raise Invalid("too many dB conversions in one call; split the batch")
        self.left -= 1
        return param.str_for_value(value)


def db_to_value(param, db, budget, label):
    """The parameter value whose display is ``db`` (bisection; the display rises with value)."""
    lo, hi = float(param.min), float(param.max)
    top = parse_db(budget.display(param, hi))
    if top is None:
        raise Invalid(f"{label}: this parameter has no dB display")
    if db > top + DB_TOLERANCE:
        raise Invalid(f"{label}: {db} dB is above the maximum {top} dB")
    if db >= top:
        return hi
    for _ in range(BISECT_STEPS):
        mid = (lo + hi) / 2
        shown = parse_db(budget.display(param, mid))
        if shown is None:
            raise Invalid(f"{label}: unexpected display while converting dB")
        if abs(shown - db) <= DB_TOLERANCE / 5:
            return mid
        if shown < db:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def _param_row(param):
    value = _get(param, "value")
    row = {"value": value}
    try:
        row["display"] = param.str_for_value(value)
    except Exception:  # noqa: BLE001
        row["display"] = None
    return row


# ---- get_tracks -----------------------------------------------------------------------------


def _kind(song, track):
    if track == song.master_track:
        return "master"
    if any(track == r for r in song.return_tracks):
        return "return"
    if _get(track, "is_foldable"):
        return "group"
    return "midi" if _get(track, "has_midi_input") else "audio"


def _mixer(song, track):
    mixer = track.mixer_device
    out = {
        "volume": _param_row(mixer.volume),
        "pan": _get(mixer.panning, "value"),
        "sends": [
            {"send": i, **_param_row(s)} for i, s in enumerate(list(_get(mixer, "sends", ())))
        ],
    }
    activator = _get(mixer, "track_activator")
    if activator is not None:
        out["activator"] = bool(activator.value)
    assign = _get(mixer, "crossfade_assign")
    if assign is not None:
        out["crossfade"] = {v: k for k, v in CROSSFADE.items()}.get(int(assign))
    if track == song.master_track:
        out["crossfader"] = _get(mixer.crossfader, "value")
        out["cue_volume"] = _param_row(mixer.cue_volume)
    return out


def _routing(track):
    out = {}
    for side in ("input", "output"):
        kind = _get(track, f"{side}_routing_type")
        channel = _get(track, f"{side}_routing_channel")
        if kind is None:
            continue
        out[f"{side}_routing"] = {
            "type": _get(kind, "display_name"),
            "channel": _get(channel, "display_name"),
            "available": [
                _get(t, "display_name")
                for t in list(_get(track, f"available_{side}_routing_types", ()) or ())[
                    :ROUTING_LIMIT
                ]
            ],
        }
    return out


class _Diagnostics:
    """Routing findings for one get_tracks call; the whole Set's routing is scanned once."""

    def __init__(self, song):
        self.master = song.master_track
        self.rows, self._resolved = routable_tracks(song), {}
        self.dependents = route_dependents(self.rows)
        names = {}
        for sel, track in self.rows:
            names.setdefault(track.name, []).append(sel)
        self.shared = {name: sels for name, sels in names.items() if len(sels) > 1}

    def _output(self, track):
        """``(state, position)``: where the output goes, and the target's position in ``rows``
        when it is exactly one track."""
        return self._resolve(track)[:2]

    def _resolve(self, track):
        """``(state, position, basis)``, cached for this call. ``basis`` names what decided it."""
        held = self._resolved.get(id(track))
        if held is None:  # the entry keeps the track alive, so its id is not reused
            held = self._resolved[id(track)] = (track, self._read_output(track))
        return held[1]

    def _read_output(self, track):
        route = _get(track, "output_routing_type")
        if route is None:
            return "unknown", None, "unreadable"
        raw = str(_get(route, "display_name") or "")
        label, category = raw.strip().lower(), route_category(route)
        group = _get(track, "group_track")
        if label == "sends only":
            return "sends_only", None, "label"
        if category == "invalid" or label in ("", "no output"):
            return "missing", None, "label"
        attached = _get(route, "attached_object")
        at = attached_position(self.rows, attached)
        if at is not None:
            if group is not None and _same(self.rows[at][1], group):
                return "group", None, "attached_object"
            if category == "parent_group_track":
                return "unknown", None, "conflict"
            return "track", at, "attached_object"
        if attached_position([("master", self.master)], attached) is not None:
            return "main", None, "attached_object"
        if category == "parent_group_track":
            return ("unknown" if group is None else "group"), None, "category"
        if category == "master":
            return "main", None, "category"
        named = labelled_positions(self.rows, raw)
        parent = group is not None and any(_same(self.rows[n][1], group) for n in named)
        if category in FOREIGN_CATEGORIES:
            # labelled like the parent but declared to leave the Set: neither is established
            return ("unknown", None, "conflict") if parent else ("other", None, "category")
        if attached is not None:
            return "unknown", None, "unidentified_object"
        if category in (None, "track") and named:
            if len(named) > 1:
                return "track", None, "ambiguous_label"
            return ("group", None, "label") if parent else ("track", named[0], "label")
        if parent:
            # a category this script does not know: only a label nothing else shares counts
            if len(named) > 1 or label in MAIN_LABELS or self._destinations(track, raw) > 1:
                return "unknown", None, "ambiguous_label"
            return "group", None, "unique_parent_label"
        if not named and group is not None and label == "group":
            return "group", None, "label"
        if not named and label in MAIN_LABELS:
            return "main", None, "label"
        return "unknown", None, "unrecognized"

    @staticmethod
    def _destinations(track, label):
        """How many of the track's available outputs carry ``label`` (0: list unreadable)."""
        available = _get(track, "available_output_routing_types", ()) or ()
        return sum(1 for r in available if _get(r, "display_name") == label)

    def _evidence(self, track):
        """What the output verdict rests on: plain, bounded data, never a Live object."""
        route = _get(track, "output_routing_type")
        label = str(_get(route, "display_name") or "")
        category, attached = route_category(route), _get(route, "attached_object")
        kind = None if attached is None else type(attached).__name__[:EVIDENCE_TEXT]
        at = attached_position(self.rows, attached)
        named = [self.rows[n][0] for n in labelled_positions(self.rows, label)]
        parent = attached_position(self.rows, _get(track, "group_track"))
        return {
            "basis": self._resolve(track)[2],
            "label": label[:EVIDENCE_TEXT],
            "category": None if category is None else category[:EVIDENCE_TEXT],
            "attached_class": kind,
            "attached_track": None if at is None else self.rows[at][0],
            "parent": None if parent is None else self.rows[parent][0],
            "label_tracks": named[:EVIDENCE_TRACKS],
            "label_track_count": len(named),
        }

    def _reaches_group(self, track):
        """Whether the output arrives at the track's own group, directly or through tracks in
        between. None when a hop cannot be identified (unknown, not a bypass)."""
        group = _get(track, "group_track")
        for _ in range(len(self.rows) + 1):
            state, at = self._output(track)
            if state == "group":
                track = _get(track, "group_track")
            elif state == "track" and at is not None:
                track = self.rows[at][1]
            else:
                return None if state in ("unknown", "track") else False
            if _same(track, group):
                return True
        return False

    def row(self, track):
        if track == self.master:
            return {"output": None, "consumers": [], "consumer_count": 0, "issues": []}
        issues = []

        def issue(code, message):
            issues.append({"code": code, "message": message})

        state, at = self._output(track)
        output = {"state": state}
        if at is not None:
            output["track"] = self.rows[at][0]
        grouped = _get(track, "group_track") is not None
        if (grouped or state == "unknown") and _get(track, "output_routing_type") is not None:
            output["evidence"] = self._evidence(track)
        if state == "sends_only":
            sends = list(_get(_get(track, "mixer_device"), "sends", ()) or ())
            up = [i for i, s in enumerate(sends) if s.value > s.min]
            output["active_sends"] = up
            if up:
                issue("sends_only_active", f"output is Sends Only; heard only through sends {up}")
            else:
                issue("sends_only_silent", "output is Sends Only and every send is down: silent")
        elif state == "missing":
            issue("missing_output", "the track has no working output destination")
        if grouped and state != "missing":
            reaches = self._reaches_group(track)
            if reaches is False:
                issue("group_bypass", "the output does not pass through the track's own group")
            elif reaches is None:
                issue(
                    "group_route_unknown",
                    "cannot tell whether the output passes through the track's own group; this "
                    "is not evidence of a bypass",
                )

        position = next(n for n, (_sel, t) in enumerate(self.rows) if _same(t, track))
        consumers = [d for d in self.dependents[position] if d["via"] == "input"]
        live = [d["track"] for d in consumers if d["pre_fx"] and d["active"]]
        if live and _get(track, "mute"):
            issue(
                "muted_source_in_use",
                f"muted, but tracks {live[:DEPENDENT_LIMIT]} still take its Pre FX signal; "
                "deleting it would cut them off",
            )
        if track.name in self.shared:
            issue(
                "ambiguous_name",
                f"tracks {self.shared[track.name]} share this name, so a routing display name "
                "cannot tell them apart",
            )
        return {
            "output": output,
            "consumers": consumers[:DEPENDENT_LIMIT],
            "consumer_count": len(consumers),
            "issues": issues,
        }


def _track_row(ctx, sel, track, include):
    song = ctx.song
    kind = _kind(song, track)
    row = {
        "track": sel,
        "name": track.name,
        "kind": kind,
        "color_index": _get(track, "color_index"),
        "mute": _get(track, "mute"),
        "solo": _get(track, "solo"),
    }
    if kind not in ("return", "master"):
        row["arm"] = _get(track, "arm") if _get(track, "can_be_armed") else None
        monitoring = _get(track, "current_monitoring_state")
        row["monitoring"] = {v: k for k, v in MONITORING.items()}.get(monitoring)
    if "groups" in include:
        row["is_foldable"] = _get(track, "is_foldable")
        row["fold_state"] = _get(track, "fold_state") if row["is_foldable"] else None
        group = _get(track, "group_track")
        row["group"] = None
        if group is not None:
            for i, t in enumerate(song.tracks):
                if t == group:
                    row["group"] = i
    if "mixer" in include:
        row["mixer"] = _mixer(song, track)
    if "devices" in include:
        row["devices"] = [
            {"index": i, "name": d.name, "class_name": d.class_name}
            for i, d in enumerate(list(track.devices)[:LIST_LIMIT])
        ]
    if "slots" in include and kind not in ("return", "master"):
        slots = list(track.clip_slots)[:SLOT_LIMIT]
        row["slots"] = [
            {
                "scene": i,
                "has_clip": s.has_clip,
                "clip": s.clip.name if s.has_clip else None,
                "is_playing": _get(s, "is_playing"),
                "is_triggered": _get(s, "is_triggered"),
            }
            for i, s in enumerate(slots)
        ]
    if "routing" in include:
        row.update(_routing(track))
    if "meters" in include:
        row["meters"] = {f: _get(track, f"output_meter_{f}") for f in ("left", "right", "level")}
    return row


def _all_selectors(song):
    sels = list(range(min(len(song.tracks), LIST_LIMIT)))
    sels += [f"return:{i}" for i in range(len(song.return_tracks))]
    return sels + ["master"]


def get_tracks(ctx, p):
    song = ctx.song
    include = p.get("include") or []
    if not isinstance(include, list) or any(s not in INCLUDES for s in include):
        raise Invalid(f"'include' must be a list of {list(INCLUDES)}")
    sels = p.get("tracks")
    if sels is None:
        sels = _all_selectors(song)
    elif not isinstance(sels, list) or not 1 <= len(sels) <= LIST_LIMIT:
        raise Invalid(f"'tracks' must be a list of 1..{LIST_LIMIT} track selectors")
    diagnostics = _Diagnostics(song) if "diagnostics" in include else None
    rows = []
    for sel in sels:
        _kind_name, track, _snap = owner_node(song, sel)
        row = _track_row(ctx, sel, track, include)
        if diagnostics is not None:
            row["diagnostics"] = diagnostics.row(track)
        rows.append(row)
    return {
        "generation": ctx.safety.generation,
        "track_count": len(song.tracks),
        "return_count": len(song.return_tracks),
        "tracks": rows,
    }


# ---- create_tracks --------------------------------------------------------------------------


def _name(value, label):
    if not isinstance(value, str) or len(value) > 256:
        raise Invalid(f"{label}: 'name' must be a string of at most 256 characters")
    return value


def _color(value, label):
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 69:
        raise Invalid(f"{label}: 'color_index' must be an integer 0..69")
    return value


def _items(p, key):
    items = p.get(key)
    if not isinstance(items, list) or not 1 <= len(items) <= BATCH_LIMIT:
        raise Invalid(f"{key!r} must be a list of 1..{BATCH_LIMIT} objects")
    if not all(isinstance(i, dict) for i in items):
        raise Invalid(f"every item in {key!r} must be an object")
    return items


# Track structure is slow in Live (measured on 12.2: about 0.17 s per created track, 0.2 s
# per duplicated empty track; a 64-track create ran 11-13 s). One call must finish inside the
# bridge's 10 s request budget, or an applied batch is reported as "may have been applied".
TRACK_BATCH = {"create_tracks": 32, "delete_tracks": 32, "duplicate_tracks": 16}


def _track_batch(method, count):
    limit = TRACK_BATCH[method]
    if count > limit:
        raise Invalid(
            f"{method} takes at most {limit} tracks per call (larger batches outrun the "
            "bridge deadline); split the batch"
        )


def create_tracks(ctx, p, _t):
    song = ctx.song
    items = _items(p, "tracks")
    _track_batch("create_tracks", len(items))
    prepared = []
    for n, item in enumerate(items):
        label = f"tracks[{n}]"
        kind = item.get("kind")
        if kind not in ("midi", "audio", "return"):
            raise Invalid(f"{label}: 'kind' must be 'midi', 'audio' or 'return'")
        index = item.get("index", -1)
        if isinstance(index, bool) or not isinstance(index, int) or index < -1:
            raise Invalid(f"{label}: 'index' must be -1 (end) or a track index")
        if kind == "return" and index != -1:
            raise Invalid(f"{label}: a return track is always added at the end (index -1)")
        name = _name(item["name"], label) if item.get("name") is not None else None
        color = _color(item["color_index"], label) if item.get("color_index") is not None else None
        prepared.append((kind, index, name, color))

    def write(entry):
        kind, index, name, color = entry
        if kind == "return":
            song.create_return_track()
            seq, prefix = song.return_tracks, "return:"
            at = len(seq) - 1
        else:
            count = len(song.tracks)
            at = count if index == -1 or index > count else index
            (song.create_midi_track if kind == "midi" else song.create_audio_track)(
                -1 if index == -1 else at
            )
            seq, prefix = song.tracks, ""
            at = len(seq) - 1 if index == -1 else at
        track = seq[at]
        if kind != "return":
            created_ledger.add(ctx, created_ledger.TRACK, track)
        if name is not None:
            track.name = name
        if color is not None:
            track.color_index = color
        return {
            "kind": kind,
            "track": f"{prefix}{at}" if prefix else at,
            "name": track.name,
            "color_index": _get(track, "color_index"),
        }

    return run_writes(prepared, write)


# ---- create_group (from an empty seed group) --------------------------------------------------
#
# Live has no API to group tracks. Duplicating a group that holds one empty track gives a new
# group, and a track created at that empty track's index joins the group. The empty track stays
# last as the placeholder, renamed so no two tracks share its name. Nothing is moved, deleted or
# undone.

GROUP_MEMBER_LIMIT = 16  # with the duplicate, about 4 s of the bridge's 10 s request budget


def _group_name(value, label):
    name = _name(value, label)
    if not name or name != name.strip():
        raise Invalid(f"{label}: 'name' must not be empty or start or end with a space")
    return name


def _placeholder_name(group, taken):
    """A name for the copied empty track that no track has or is about to get. ``taken`` holds
    casefolded names."""
    n = 1
    while True:
        suffix = " Placeholder" if n == 1 else f" Placeholder {n}"
        name = group[: 256 - len(suffix)] + suffix
        if name.casefold() not in taken:
            return name
        n += 1


def _seed_refusal(what, problem):
    return Refused("unsuitable_seed", f"{what} {problem}")


def _carried_over(track):
    """Content, devices or mixer state a duplicate would silently carry over, or None."""
    try:
        devices = len(track.devices)
        clips = any(s.has_clip for s in track.clip_slots)
        if not track.is_foldable:  # Live raises on a group's arrangement_clips
            lanes = list(_get(track, "take_lanes", ()) or ())
            clips = clips or any(len(t.arrangement_clips) for t in [track, *lanes])
        mixer = track.mixer_device
        sends = list(mixer.sends)
        send_up = any(s.value > s.min for s in sends)
        muted = bool(track.mute or track.solo)
    except Exception as exc:  # noqa: BLE001 - unreadable is not empty
        log_failure("group seed", exc)
        return "could not be read, so it cannot be shown to be empty"
    no_side = CROSSFADE["none"]
    params = [_get(mixer, key) for key in ("volume", "panning", "track_activator")]
    found = (
        (devices, "has devices"),
        (clips, "has clips"),
        (send_up, "has a send turned up"),
        (muted, "is muted or soloed"),
        (_get(track, "can_be_armed") and _get(track, "arm"), "is armed"),
        (_get(mixer, "crossfade_assign", no_side) != no_side, "is assigned to the crossfader"),
        (any(_get(p, "automation_state", 0) for p in [*params, *sends]), "has mixer automation"),
    )
    return next((text for hit, text in found if hit), None)


def _seed_placeholder(song, seed):
    """The seed's single empty child, once the seed is safe to duplicate."""
    if not _get(seed, "is_foldable"):
        raise _seed_refusal("the seed", "is not a group track")
    if _get(seed, "group_track") is not None:
        raise _seed_refusal("the seed", "is nested in another group")
    children = [t for t in song.tracks if _same(_get(t, "group_track"), seed)]
    if len(children) != 1:
        raise _seed_refusal("the seed", f"must hold exactly one track, not {len(children)}")
    child = children[0]
    if _get(child, "is_foldable"):
        raise _seed_refusal("the seed's child", "is itself a group")
    if position_of(song.tracks, child) != position_of(song.tracks, seed) + 1:
        raise _seed_refusal("the seed's child", "is not directly below it")
    for track, what in ((seed, "the seed"), (child, "the seed's child")):
        problem = _carried_over(track)
        if problem:
            raise _seed_refusal(what, problem)
    routes = _Diagnostics(song)
    for track, what, wanted, where in (
        (seed, "the seed", "main", "Main"),
        (child, "the seed's child", "group", "its group"),
    ):
        state, _at, basis = routes._resolve(track)
        if state == "unknown":
            raise _seed_refusal(what, f"cannot be confirmed to output to {where} ({basis})")
        if state != wanted:
            raise _seed_refusal(what, f"does not output to {where}")
    source = _get(child, "input_routing_type")
    if routed_positions(routes.rows, source) or route_category(source) == "track":
        raise _seed_refusal("the seed's child", "takes its input from another track")
    if _get(child, "current_monitoring_state") == MONITORING["in"]:
        raise _seed_refusal("the seed's child", "has monitoring set to In")
    return child


def _group_plan(song, p, seed):
    """Every check, before any write -> ``(placeholder, name, [(kind, name)],
    placeholder name)``."""
    expected = p.get("expect_name")
    if not isinstance(expected, str):
        raise Invalid("'expect_name' (the seed's exact name) is required")
    if seed.name != expected:
        raise Refused(
            "name_mismatch", f"expected seed {expected!r} but the track is named {seed.name!r}"
        )
    name = _group_name(p.get("name"), "group")
    items = _items(p, "members")
    if len(items) > GROUP_MEMBER_LIMIT:
        raise Invalid(f"'members' takes at most {GROUP_MEMBER_LIMIT} tracks")
    members = []
    for n, item in enumerate(items):
        if item.get("kind") not in ("midi", "audio"):
            raise Invalid(f"members[{n}]: 'kind' must be 'midi' or 'audio'")
        members.append((item["kind"], _group_name(item.get("name"), f"members[{n}]")))
    existing = [t.name for t in [*song.tracks, *song.return_tracks, song.master_track]]
    if existing.count(seed.name) > 1:
        raise Refused("ambiguous_name", f"several tracks are named {seed.name!r}")
    taken = {n.strip().casefold() for n in existing}
    for wanted in [name, *(m[1] for m in members)]:
        if wanted.casefold() in taken:
            raise Refused(
                "ambiguous_name",
                f"{wanted!r} is already a track name or is given twice (case is ignored)",
            )
        taken.add(wanted.casefold())
    return _seed_placeholder(song, seed), name, members, _placeholder_name(name, taken)


def _track_brief(song, track):
    return {
        "track": position_of(song.tracks, track),
        "name": track.name,
        "kind": _kind(song, track),
    }


def _seed_row(song, seed, placeholder):
    """The seed, with the mixer values the new group and placeholder inherit from it."""

    def row(track):
        mixer = track.mixer_device
        values = {"volume": _param_row(mixer.volume), "pan": _get(mixer.panning, "value")}
        return {**_track_brief(song, track), "mixer": values}

    return {**row(seed), "placeholder": row(placeholder)}


def preview_group(ctx, p):
    """The dry run of ``create_group``: the same checks, then the expected layout."""
    song = ctx.song
    seed = ctx.safety.resolve("track", p.get("seed"), song).obj
    require(ctx, "track.group_from_seed", ((song, "duplicate_track"),))
    placeholder, name, members, spare = _group_plan(song, p, seed)
    at = position_of(song.tracks, placeholder) + 1
    last = at + 1 + len(members)
    return {
        "status": "complete",
        "applied": [],
        "items": [],
        "stopped_at": None,
        "error": None,
        "dry_run": True,
        "generation": ctx.safety.generation,
        "seed": _seed_row(song, seed, placeholder),
        "plan": {
            "group": {"track": at, "name": name},
            "members": [
                {"track": at + 1 + n, "name": member, "kind": kind}
                for n, (kind, member) in enumerate(members)
            ],
            "placeholder": {"track": last, "name": spare, "kind": _kind(song, placeholder)},
            "shifted": {"from": at, "by": len(members) + 2},
        },
        "unverified": ["track.group_from_seed"],
    }


def _group_report(ctx, before, made, seed, wanted):
    """What exists now, read from Live: every track this call added, by identity, and what
    differs from the request. ``wanted`` is ``[(kind, name)]`` for the members."""
    song = ctx.song
    now = list(song.tracks)
    group, placeholder, members = made["group"], made["placeholder"], made["members"]
    routes = _Diagnostics(song)
    created, problems = [], []
    for track in now:
        if any(_same(track, b) for b in before):
            continue
        row = _track_brief(song, track)
        if _same(track, group):
            row["role"] = "group"
        elif _same(track, placeholder):
            row["role"] = "placeholder"
        elif any(_same(track, m) for m in members):
            row["role"] = "member"
        else:
            row["role"] = "unidentified"
            problems.append(f"track {row['track']} was added but could not be identified")
        row["output"] = routes._output(track)[0]
        expected = "main"
        if row["role"] != "group":
            expected = "group"
            row["in_group"] = group is not None and _same(_get(track, "group_track"), group)
            if not row["in_group"]:
                problems.append(f"track {row['track']} is not in the new group")
        if row["output"] != expected:
            problems.append(f"track {row['track']} outputs to {row['output']}, not {expected}")
        created.append(row)
    if group is not None and group.name != made["name"]:
        problems.append("the new group does not have the requested name")
    if placeholder is not None and placeholder.name != made["placeholder_name"]:
        problems.append("the placeholder does not have its unique name")
    for member, (kind, name) in zip(members, wanted):  # noqa: B905 - a partial run made fewer
        if member.name != name or _kind(song, member) != kind:
            problems.append(f"member {name!r} does not have the requested name and kind")
    if sum(1 for t in now if _same(_get(t, "group_track"), seed)) != 1:
        problems.append("the seed no longer holds exactly one track")

    def role(which):
        return next((r for r in created if r["role"] == which), None)

    return {
        "track_count": len(now),
        "created": created,
        "group": role("group"),
        "members": [r for r in created if r["role"] == "member"],
        "placeholder": role("placeholder"),
        # tracks that were at or after ``from`` before the call moved down by ``by``
        "shifted": {"from": created[0]["track"], "by": len(created)} if created else None,
        "problems": problems,
    }


def create_group(ctx, p, t):
    song, seed = ctx.song, t["seed"].obj
    require(ctx, "track.group_from_seed", ((song, "duplicate_track"),))
    source, name, wanted, spare = _group_plan(song, p, seed)
    seed_row = _seed_row(song, seed, source)
    before = list(song.tracks)
    made = {"group": None, "placeholder": None, "members": [], "name": name}
    made["placeholder_name"] = spare

    def duplicate():
        song.duplicate_track(position_of(song.tracks, seed))
        new = [x for x in song.tracks if not any(_same(x, b) for b in before)]
        groups = [x for x in new if _get(x, "is_foldable")]
        if len(new) != 2 or len(groups) != 1:
            raise Invalid(f"the duplicate added {len(new)} tracks, not one group and one child")
        group = groups[0]
        child = new[1] if _same(new[0], group) else new[0]
        made["group"], made["placeholder"] = group, child
        if _get(group, "group_track") is not None:
            raise Invalid("the duplicated group is nested in another group")
        if not _same(_get(child, "group_track"), group):
            raise Invalid("the duplicated child is not in the duplicated group")
        for track, what in ((group, "the duplicated group"), (child, "the duplicated child")):
            problem = _carried_over(track)
            if problem:
                raise Invalid(f"{what} {problem}")
        group.name = name
        child.name = spare
        return {"step": "group", **_track_brief(song, group)}

    def create(kind, member_name):
        placeholder = made["placeholder"]
        at, count = position_of(song.tracks, placeholder), len(song.tracks)
        (song.create_midi_track if kind == "midi" else song.create_audio_track)(at)
        if len(song.tracks) != count + 1 or not _same(song.tracks[at + 1], placeholder):
            raise Invalid("the new track did not land directly above the placeholder")
        track = song.tracks[at]
        made["members"].append(track)
        track.name = member_name
        if not _same(_get(track, "group_track"), made["group"]):
            raise Invalid(f"track {at} was created outside the new group")
        return {"step": "member", **_track_brief(song, track)}

    steps = [duplicate, *(lambda m=m: create(*m) for m in wanted)]
    receipt = run_writes(steps, lambda step: step())
    report = read_after(lambda: _group_report(ctx, before, made, seed, wanted), "group report")
    receipt.update(report)
    unproven = next((k for k in ("readback_error", "problems") if report.get(k)), None)
    if receipt["status"] == "complete" and unproven:
        receipt["status"] = "partial"
        receipt["error"] = f"every step ran, but the result is not as requested; see {unproven!r}"
    receipt.update(
        dry_run=False,
        generation=ctx.safety.generation,
        seed=seed_row,
        unverified=["track.group_from_seed"],
    )
    return receipt


# ---- set_tracks -----------------------------------------------------------------------------


def _bool_field(item, key, label):
    if not isinstance(item[key], bool):
        raise Invalid(f"{label}: {key!r} must be a bool")
    return item[key]


def _routing_entry(ctx, track, item, side, label):
    """Allowlist: ``type`` must be a display_name in ``available_<side>_routing_types``; the
    channel (optional) is matched after the type is set, against the then-available channels."""
    spec = item[f"{side}_routing"]
    if not isinstance(spec, dict) or not isinstance(spec.get("type"), str):
        raise Invalid(f"{label}: '{side}_routing' must be {{type, channel?}}")
    attr = f"available_{side}_routing_types"
    require(ctx, "track.routing", ((track, attr), (track, f"{side}_routing_type")))
    types = [t for t in getattr(track, attr) if t.display_name == spec["type"]]
    if len(types) != 1:
        names = [t.display_name for t in list(getattr(track, attr))[:ROUTING_LIMIT]]
        raise Invalid(f"{label}: {side} routing type must be one of {names}")
    channel = spec.get("channel")
    if channel is not None and not isinstance(channel, str):
        raise Invalid(f"{label}: routing 'channel' must be a display name string")

    def apply():
        setattr(track, f"{side}_routing_type", types[0])
        if channel is not None:
            found = [
                c
                for c in getattr(track, f"available_{side}_routing_channels")
                if c.display_name == channel
            ]
            if len(found) != 1:
                raise RuntimeError(f"no unique {side} routing channel {channel!r}")
            setattr(track, f"{side}_routing_channel", found[0])
        return {
            "type": getattr(track, f"{side}_routing_type").display_name,
            "channel": _get(_get(track, f"{side}_routing_channel"), "display_name"),
        }

    return apply


def _set_attr(obj, attribute, value):
    def apply():
        setattr(obj, attribute, value)
        return getattr(obj, attribute)

    return apply


def _track_fields(ctx, resolved, item, label):
    track, kind = resolved.obj, resolved.path[-1][0]
    fields = []
    if item.get("name") is not None:
        fields.append(("name", _set_attr(track, "name", _name(item["name"], label))))
    if item.get("color_index") is not None:
        color = _color(item["color_index"], label)
        fields.append(("color_index", _set_attr(track, "color_index", color)))
    for key in ("mute", "solo"):
        if item.get(key) is not None:
            if kind == "master":
                raise Invalid(f"{label}: the master track has no {key!r}")
            fields.append((key, _set_attr(track, key, _bool_field(item, key, label))))
    if item.get("arm") is not None:
        if kind != "track" or not _get(track, "can_be_armed"):
            raise Invalid(f"{label}: this track cannot be armed")
        fields.append(("arm", _set_attr(track, "arm", _bool_field(item, "arm", label))))
    if item.get("monitoring") is not None:
        state = MONITORING.get(item["monitoring"])
        if state is None or kind != "track":
            raise Invalid(f"{label}: 'monitoring' is in|auto|off on a regular track")
        require(ctx, "track.monitoring", ((track, "current_monitoring_state"),))
        fields.append(("monitoring", _set_attr(track, "current_monitoring_state", state)))
    if item.get("fold") is not None:
        require(ctx, "track.fold", ((track, "fold_state"),))
        if not _get(track, "is_foldable"):
            raise Invalid(f"{label}: only a group track can be folded")
        fold = int(_bool_field(item, "fold", label))
        fields.append(("fold", _set_attr(track, "fold_state", fold)))
    for side in ("input", "output"):
        if item.get(f"{side}_routing") is not None:
            if kind == "master" and side == "input":
                raise Invalid(f"{label}: the master track has no input routing")
            fields.append((f"{side}_routing", _routing_entry(ctx, track, item, side, label)))
    if not fields:
        raise Invalid(f"{label}: give at least one field to set")
    return fields


def _flatten(ctx, p, t, build):
    """Pass 1 over gate-resolved list targets -> ``(target, field, apply, requested)`` entries."""
    prepared = []
    for n, (item, resolved) in enumerate(zip(p["targets"], t["targets"], strict=True)):
        for field, apply, *rest in build(ctx, resolved, item, f"targets[{n}]"):
            prepared.append((n, field, apply, rest[0] if rest else None))
    return prepared


def _write(entry):
    target, field, apply, requested = entry
    row = {"target": target, "field": field, "actual": apply()}
    if requested is not None:
        row["requested"] = requested
    return row


def _owner_kinds(t, allowed):
    for n, resolved in enumerate(t["targets"]):
        if resolved.path[-1][0] not in allowed:
            raise Invalid(f"targets[{n}] must be one of {list(allowed)}")


def set_tracks(ctx, p, t):
    _owner_kinds(t, ("track", "return_track", "master"))
    return run_writes(_flatten(ctx, p, t, _track_fields), _write)


# ---- set_mixer ------------------------------------------------------------------------------


def _mixer_value(param, item, key_db, key_value, budget, label, lo=None, hi=None):
    """A ``*_db`` (bisection) or a raw value -> ``(value, requested_db)``."""
    if item.get(key_db) is not None and item.get(key_value) is not None:
        raise Invalid(f"{label}: give {key_db!r} or {key_value!r}, not both")
    if item.get(key_db) is not None:
        db = _number(item[key_db], key_db, -math.inf)
        return db_to_value(param, float(db), budget, label), float(db)
    lo = param.min if lo is None else lo
    hi = param.max if hi is None else hi
    return float(_number(item[key_value], key_value, lo, hi)), None


def _write_param(param, value, requested_db):
    def apply():
        param.value = value
        row = _param_row(param)
        if requested_db is not None:
            shown = parse_db(row["display"])
            row["matches"] = shown is not None and abs(shown - requested_db) <= DB_TOLERANCE
        return row

    return apply


def _mixer_fields(budget):
    def build(ctx, resolved, item, label):
        track, kind = resolved.obj, resolved.path[-1][0]
        mixer = track.mixer_device
        fields = []
        if item.get("volume_db") is not None or item.get("volume") is not None:
            require(ctx, "mixer.db")
            value, db = _mixer_value(mixer.volume, item, "volume_db", "volume", budget, label)
            fields.append(("volume", _write_param(mixer.volume, value, db), db))
        if item.get("pan") is not None:
            pan = float(_number(item["pan"], "pan", -1.0, 1.0))
            fields.append(("pan", _write_param(mixer.panning, pan, None), pan))
        for n, send in enumerate(item.get("sends") or []):
            if not isinstance(send, dict):
                raise Invalid(f"{label}: each send must be an object {{send, db|value}}")
            sends = list(mixer.sends)
            i = _index(send.get("send"), f"{label}.sends[{n}].send", len(sends))
            value, db = _mixer_value(sends[i], send, "db", "value", budget, label)
            fields.append((f"send[{i}]", _write_param(sends[i], value, db), db))
        if item.get("activator") is not None:
            if kind == "master":
                raise Invalid(f"{label}: the master track has no activator")
            on = 1.0 if _bool_field(item, "activator", label) else 0.0
            fields.append(("activator", _write_param(mixer.track_activator, on, None), None))
        if item.get("crossfade") is not None:
            assign = CROSSFADE.get(item["crossfade"])
            if assign is None or kind == "master":
                raise Invalid(f"{label}: 'crossfade' is A|none|B on a non-master track")
            require(ctx, "mixer.crossfade", ((mixer, "crossfade_assign"),))
            fields.append(("crossfade", _set_attr(mixer, "crossfade_assign", assign), None))
        for key in ("crossfader", "cue_volume_db", "cue_volume"):
            if item.get(key) is not None and kind != "master":
                raise Invalid(f"{label}: {key!r} is a master-track field")
        if kind == "master":
            if item.get("crossfader") is not None:
                require(ctx, "mixer.master", ((mixer, "crossfader"),))
                x = float(_number(item["crossfader"], "crossfader", -1.0, 1.0))
                fields.append(("crossfader", _write_param(mixer.crossfader, x, None), x))
            if item.get("cue_volume_db") is not None or item.get("cue_volume") is not None:
                require(ctx, "mixer.master", ((mixer, "cue_volume"),))
                cue = mixer.cue_volume
                value, db = _mixer_value(cue, item, "cue_volume_db", "cue_volume", budget, label)
                fields.append(("cue_volume", _write_param(cue, value, db), db))
        if not fields:
            raise Invalid(f"{label}: give at least one mixer field")
        return fields

    return build


def set_mixer(ctx, p, t):
    _owner_kinds(t, ("track", "return_track", "master"))
    receipt = run_writes(_flatten(ctx, p, t, _mixer_fields(_Budget())), _write)
    receipt["mismatched"] = [
        f"targets[{r['target']}].{r['field']}"
        for r in receipt["applied"]
        if isinstance(r["actual"], dict) and r["actual"].get("matches") is False
    ]
    return receipt


# ---- structural routes (live_delete / live_duplicate) -----------------------------------------


def delete_tracks(ctx, p, t):
    song = ctx.song
    _owner_kinds(t, ("track", "return_track"))
    resolved = t["targets"]
    _track_batch("delete_tracks", len(resolved))
    require(ctx, "track.delete")
    regular = sum(1 for r in resolved if r.path[-1][0] == "track")
    if regular and regular >= len(song.tracks):
        raise Invalid("a Set must keep at least one regular track")
    created_ledger.require_own(ctx, p, resolved)

    def write(r):
        kind, name = r.path[-1][0], r.obj.name
        if kind == "track":
            at = position_of(song.tracks, r.obj)
            song.delete_track(at)
        else:
            at = position_of(song.return_tracks, r.obj)
            song.delete_return_track(at)
        return {"kind": kind, "index": at, "name": name}

    return run_writes(for_deletion(resolved), write)


def duplicate_tracks(ctx, p, t):
    song = ctx.song
    _owner_kinds(t, ("track",))
    _track_batch("duplicate_tracks", len(t["targets"]))
    require(ctx, "track.duplicate", ((song, "duplicate_track"),))
    ordered = sorted(t["targets"], key=lambda r: -r.path[-1][2].get("index", 0))

    def write(r):
        at = position_of(song.tracks, r.obj)
        song.duplicate_track(at)
        copy = song.tracks[at + 1]
        return {"kind": "track", "source": at, "track": at + 1, "name": copy.name}

    return run_writes(ordered, write)


TARGETS = (("targets", "ref", ANY_KIND),)

METHODS = {
    "tracks": (tracks, READ, None),
    "get_tracks": (get_tracks, READ, None),
    "create_track": (create_track, WRITE, ()),
    "create_tracks": (create_tracks, WRITE, ()),
    "preview_group": (preview_group, READ, None),
    "create_group": (create_group, WRITE, (("seed", "track"),)),
    "set_track_name": (set_track_name, WRITE, (("track", "track"),)),
    "set_track_color": (set_track_color, WRITE, (("track", "track"),)),
    "set_tracks": (set_tracks, WRITE, TARGETS),
    "set_mixer": (set_mixer, WRITE, TARGETS),
    "delete_tracks": (delete_tracks, WRITE, TARGETS),
    "duplicate_tracks": (duplicate_tracks, WRITE, TARGETS),
}
