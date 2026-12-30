"""live_create_group: a new group from an empty seed, through the real gate and the host tool."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "remote_script"))

from abletonlivemcp import server  # noqa: E402
from abletonlivemcp.bridge import BridgeError  # noqa: E402
from AbletonLiveMCP.core import Invalid  # noqa: E402
from AbletonLiveMCP.handlers import make_dispatch  # noqa: E402
from abletonlivemcp.models_control import GroupMember  # noqa: E402
from AbletonLiveMCP.safety import Safety  # noqa: E402
from abletonlivemcp.server import ToolFailure  # noqa: E402
from abletonlivemcp.tools import tracks as track_tools  # noqa: E402


class Param:
    def __init__(self, value=0.0, lo=0.0):
        self.value, self.min, self.max, self.automation_state = value, lo, 1.0, 0

    def str_for_value(self, value):
        return f"{value:.2f}"


class Route:
    def __init__(self, name, category=None):
        self.display_name, self.category = name, category


class ParentRoute:
    """As Live shows it: the parent's current name, under a category we do not know."""

    category = "7"

    def __init__(self, group):
        self.group = group

    @property
    def display_name(self):
        return self.group.name


class Slot:
    has_clip = False


class Mixer:
    def __init__(self):
        self.volume, self.panning, self.track_activator = Param(0.85), Param(0.0, -1.0), Param(1.0)
        self.sends, self.crossfade_assign = [Param()], 1


class Track:
    def __init__(self, name, group=None, foldable=False, midi=True):
        self.name, self.group_track, self.is_foldable = name, group, foldable
        self.has_midi_input, self.can_be_armed = midi and not foldable, not foldable
        self.mute = self.solo = self.arm = False
        self.current_monitoring_state, self.color_index = 1, 0
        self.devices, self.clip_slots, self.take_lanes = [], [Slot(), Slot()], []
        self.clips, self.mixer_device = [], Mixer()
        self.input_routing_type = Route("All Ins")
        self.output_routing_type = Route("Group" if group else "Master")

    @property
    def arrangement_clips(self):
        if self.is_foldable:
            raise RuntimeError("group tracks have no arrangement clips")
        return self.clips


class Song:
    """Duplicating a group copies its children; a track created at a child's index joins."""

    def __init__(self):
        seed = Track("Seed", foldable=True)
        self.tracks = [Track("Kick"), seed, Track("Empty", seed), Track("Bass")]
        self.return_tracks, self.master_track = [Track("Rev")], Track("Master")
        self.scenes, self.cue_points, self.writes = [], [], []
        self.joins, self.fail_at = True, None

    def duplicate_track(self, i):
        self.writes.append("duplicate")
        source = self.tracks[i]
        children = [t for t in self.tracks if t.group_track is source]
        group = Track(source.name, foldable=True)
        end = i + 1 + len(children)
        self.tracks[end:end] = [group, *(Track(c.name, group) for c in children)]

    def _create(self, i, midi):
        self.writes.append("create")
        if self.fail_at == len(self.writes):
            raise RuntimeError("C:/private/path")
        group = self.tracks[i].group_track if self.joins else None
        self.tracks.insert(i, Track("new", group, midi=midi))

    def create_midi_track(self, i):
        self._create(i, True)

    def create_audio_track(self, i):
        self._create(i, False)


MEMBERS = [GroupMember(kind="midi", name="Lead"), GroupMember(kind="audio", name="Vox")]


@pytest.fixture
def song(monkeypatch):
    song = Song()
    dispatch = make_dispatch(lambda: song, object(), Safety(lambda: song, policy=lambda: False))

    def call(method, params=None, **_kwargs):
        try:
            return dispatch(method, params or {})
        except Invalid as exc:  # as the real bridge reports it
            raise BridgeError("BadRequest", str(exc), may_have_applied=False) from exc

    monkeypatch.setattr(server._bridge, "call", call)
    config = {"read_only": False, "permissions": ["edit"]}
    monkeypatch.setattr(server, "load_config", lambda: config)
    monkeypatch.setattr(track_tools.time, "sleep", lambda _seconds: None)
    return song


def create(**changes):
    args = {"seed_track": 1, "expect_name": "Seed", "name": "Synths", "members": MEMBERS}
    out = server.live_create_group(**{**args, **changes})
    assert out["provenance"] == "live_object_text_untrusted"
    return out["data"]


def test_group_is_built_around_the_placeholder(song):
    originals = list(song.tracks)
    out = create()
    names = [t.name for t in song.tracks]
    assert names == ["Kick", "Seed", "Empty", "Synths", "Lead", "Vox", "Synths Placeholder", "Bass"]
    assert out["status"] == "complete" and out["problems"] == [] and out["dry_run"] is False
    assert out["group"]["track"] == 3 and out["placeholder"]["track"] == 6
    assert [(m["track"], m["name"], m["kind"]) for m in out["members"]] == [
        (4, "Lead", "midi"),
        (5, "Vox", "audio"),
    ]
    assert all(m["in_group"] and m["output"] == "group" for m in out["members"])
    assert out["shifted"] == {"from": 3, "by": 4} and out["track_count"] == 8
    assert [t for t in song.tracks if t in originals] == originals
    assert song.writes == ["duplicate", "create", "create"]
    assert out["unverified"] == ["track.group_from_seed"]


def test_dry_run_matches_the_real_layout_and_writes_nothing(song):
    preview = create(dry_run=True)
    assert preview["dry_run"] is True and song.writes == [] and "undo_steps" not in preview
    plan, out = preview["plan"], create()
    for key in ("group", "placeholder"):
        assert plan[key]["track"] == out[key]["track"]
        assert plan[key]["name"] == out[key]["name"]
    assert [m["track"] for m in plan["members"]] == [m["track"] for m in out["members"]]
    assert plan["shifted"] == out["shifted"]


def test_parent_labelled_seed_previews_and_builds(song, monkeypatch):
    init = Track.__init__

    def labelled(self, name, group=None, **kw):
        init(self, name, group, **kw)
        if group:
            self.output_routing_type = ParentRoute(group)

    monkeypatch.setattr(Track, "__init__", labelled)
    song.tracks[2].output_routing_type = ParentRoute(song.tracks[1])
    assert create(dry_run=True)["plan"]["group"]["name"] == "Synths" and song.writes == []
    out = create()
    assert out["status"] == "complete" and out["problems"] == []
    assert all(m["output"] == "group" for m in out["members"])


def test_placeholder_name_never_collides(song):
    song.tracks[0].name = "synths placeholder"
    out = create(members=[GroupMember(kind="midi", name="Synths Placeholder 2")])
    assert out["status"] == "complete"
    assert out["placeholder"]["name"] == "Synths Placeholder 3"
    names = [t.name.casefold() for t in song.tracks]
    assert len(names) == len(set(names)) and song.tracks[2].name == "Empty"


def test_placeholder_name_fits_the_name_limit(song):
    out = create(name="S" * 256)
    assert out["status"] == "complete" and len(out["placeholder"]["name"]) == 256
    assert out["placeholder"]["name"].endswith(" Placeholder")


def _set(index, **attributes):
    def change(song):
        for key, value in attributes.items():
            setattr(song.tracks[index], key, value)

    return change


def _second_child(song):
    song.tracks.insert(3, Track("Other", song.tracks[1]))


def _no_child(song):
    del song.tracks[2]


def _send(index):
    return lambda song: setattr(song.tracks[index].mixer_device.sends[0], "value", 0.5)


def _automated(song):
    song.tracks[1].mixer_device.volume.automation_state = 1


def _slot_clip(song):
    song.tracks[2].clip_slots[1].has_clip = True


def _lane_clip(song):
    song.tracks[2].take_lanes = [type("Lane", (), {"arrangement_clips": [1]})()]


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    ("change", "message"),
    [
        (_set(1, is_foldable=False), "not a group"),
        (_set(1, group_track=Track("Outer", foldable=True)), "nested"),
        (_no_child, "exactly one"),
        (_second_child, "exactly one"),
        (_set(2, is_foldable=True), "itself a group"),
        (_set(1, devices=[1]), "seed has devices"),
        (_set(2, devices=[1]), "child has devices"),
        (_slot_clip, "has clips"),
        (_set(2, clips=[1]), "has clips"),
        (_lane_clip, "has clips"),
        (_set(2, clip_slots=None), "could not be read"),
        (_send(1), "send"),
        (_send(2), "send"),
        (_automated, "automation"),
        (_set(1, mute=True), "muted"),
        (_set(2, arm=True), "armed"),
        (_set(1, output_routing_type=Route("Bass")), "Main"),
        (_set(2, output_routing_type=Route("Master")), "its group"),
        (_set(2, output_routing_type=Route("Seed", "external")), "cannot be confirmed"),
        (_set(2, input_routing_type=Route("Bass")), "input"),
        (_set(2, current_monitoring_state=0), "monitoring"),
    ],
)
def test_unsuitable_seed_refuses_before_any_write(song, change, message, dry_run):
    change(song)
    with pytest.raises(ToolFailure, match=f"unsuitable_seed.*{message}"):
        create(dry_run=dry_run)
    assert song.writes == []


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "bass"},
        {"name": "Seed"},
        {"name": "Rev"},
        {"name": "Lead"},
        {"members": [MEMBERS[0], GroupMember(kind="audio", name="LEAD")]},
        {"members": [GroupMember(kind="midi", name="Empty")]},
    ],
)
def test_overlapping_names_refuse(song, changes):
    with pytest.raises(ToolFailure, match="ambiguous_name"):
        create(**changes)
    assert song.writes == []


def test_seed_identity_is_guarded(song):
    with pytest.raises(ToolFailure, match="name_mismatch"):
        create(expect_name="Other")
    with pytest.raises(ToolFailure, match="must not be empty or start"):
        create(name=" Synths")
    song.tracks[3].name = "Seed"
    with pytest.raises(ToolFailure, match="ambiguous_name"):
        create()
    assert song.writes == []


def test_edit_permission_is_required(song, monkeypatch):
    config = {"read_only": False, "permissions": ["transport"]}
    monkeypatch.setattr(server, "load_config", lambda: config)
    with pytest.raises(ToolFailure, match="permission_denied"):
        create()
    assert song.writes == []


def test_a_track_outside_the_group_stops_and_is_reported(song):
    song.joins = False
    out = create()
    assert out["status"] == "partial" and out["stopped_at"] == 1
    assert "outside the new group" in out["error"]
    assert [i["outcome"] for i in out["items"]] == ["applied", "unknown", "not_attempted"]
    assert out["members"][0]["in_group"] is False
    assert song.writes == ["duplicate", "create"]


def test_a_native_failure_keeps_a_sanitized_receipt(song):
    song.fail_at = 3
    out = create()
    assert out["status"] == "partial" and out["stopped_at"] == 2
    assert out["error"] == "RuntimeError: write_failed"
    assert [r["role"] for r in out["created"]] == ["group", "member", "placeholder"]
    assert out["shifted"] == {"from": 3, "by": 3}


def test_an_unexpected_duplicate_stops_before_creating_members(song, monkeypatch):
    def flat(self, i):
        self.writes.append("duplicate")
        self.tracks.insert(i + 2, Track("Seed copy"))

    monkeypatch.setattr(Song, "duplicate_track", flat)
    out = create()
    assert out["status"] == "partial" and out["stopped_at"] == 0 and out["group"] is None
    assert [r["role"] for r in out["created"]] == ["unidentified"]
    assert song.writes == ["duplicate"]


def test_a_member_routed_past_the_group_is_partial(song, monkeypatch):
    build = Song._create

    def bypass(self, i, midi):
        build(self, i, midi)
        self.tracks[i].output_routing_type = Route("Master")

    monkeypatch.setattr(Song, "_create", bypass)
    out = create()
    assert out["status"] == "partial" and out["stopped_at"] is None
    assert any("outputs to main" in p for p in out["problems"])
    assert "followup" not in out


# ---- routes Live resolves a tick after the write (seen on 12.4.17) ---------------------------


@pytest.fixture
def unrouted(song, monkeypatch):
    """Every created track first reads No Output; ``song.ticks`` run one per settle wait."""
    copy, build = Song.duplicate_track, Song._create

    def duplicate(self, i):
        copy(self, i)
        self.tracks[i + 3].output_routing_type = Route("No Output")

    def make(self, i, midi):
        build(self, i, midi)
        self.tracks[i].output_routing_type = Route("No Output")

    monkeypatch.setattr(Song, "duplicate_track", duplicate)
    monkeypatch.setattr(Song, "_create", make)
    song.ticks = []
    monkeypatch.setattr(
        track_tools.time, "sleep", lambda _seconds: song.ticks and song.ticks.pop(0)(song)
    )
    return song


def _routes_arrive(song):
    """As Live did: the audio tracks reach the group; the blank MIDI track keeps No Output."""
    for track in song.tracks[5:7]:
        track.output_routing_type = Route("Group")


MISSING = [f"track {n} outputs to missing, not group" for n in (4, 5, 6)]


def test_routes_that_arrive_a_tick_later_complete_the_receipt(unrouted):
    unrouted.ticks = [lambda _song: None, _routes_arrive]
    out = create()
    assert out["status"] == "complete" and out["error"] is None and out["problems"] == []
    assert [m["output"] for m in out["members"]] == ["missing", "group"]
    assert out["placeholder"]["output"] == "group" and out["group"]["output"] == "main"
    assert out["awaiting_instrument"] == [4] and out["members"][0]["awaiting_instrument"] is True
    assert "awaiting_instrument" not in out["members"][1]
    followup = out["followup"]
    assert followup["outcome"] == "confirmed" and followup["attempts"] == 2
    assert followup["initial"]["status"] == "partial" and followup["initial"]["problems"] == MISSING
    assert "not confirmed" in followup["note"] and "no sound" in followup["note"]
    assert [t["verdict"] for t in followup["tracks"]] == [
        "confirmed",
        "awaiting_instrument",
        "confirmed",
        "confirmed",
    ]
    assert followup["tracks"][1]["output"]["evidence"]["label"] == "No Output"
    assert unrouted.writes == ["duplicate", "create", "create"]


def _kept(out, song):
    """The partial receipt is whole and nothing was written again."""
    assert out["status"] == "partial" and out["problems"] == MISSING
    assert "every step ran" in out["error"] and "awaiting_instrument" not in out
    assert [r["role"] for r in out["created"]] == ["group", "member", "member", "placeholder"]
    assert [r["output"] for r in out["created"]] == ["main", "missing", "missing", "missing"]
    assert out["shifted"] == {"from": 3, "by": 4}
    assert song.writes == ["duplicate", "create", "create"]


def test_routes_that_never_arrive_stay_partial(unrouted):
    out = create()
    _kept(out, unrouted)
    assert out["followup"]["outcome"] == "unresolved" and out["followup"]["attempts"] == 3


def _instrument(song):
    _routes_arrive(song)
    song.tracks[4].devices = [type("Device", (), {"name": "Synth", "class_name": "Operator"})()]


def test_a_midi_track_with_a_device_and_no_output_is_not_excused(unrouted):
    unrouted.ticks = [_instrument]
    out = create()
    _kept(out, unrouted)
    assert out["followup"]["outcome"] == "unresolved"
    assert out["followup"]["tracks"][1]["verdict"] == "unresolved"


def _renamed(song):
    song.tracks[5].name = "Other"


def _moved_out(song):
    song.tracks[5].group_track = None


def _inserted(song):
    song.tracks.insert(0, Track("Late"))


def _retyped(song):
    song.tracks[5].has_midi_input = True


@pytest.mark.parametrize("change", [_renamed, _moved_out, _inserted, _retyped])
def test_a_changed_set_never_promotes_or_loses_the_receipt(unrouted, change):
    def tick(song):
        _routes_arrive(song)
        change(song)

    unrouted.ticks = [tick]
    out = create()
    _kept(out, unrouted)
    assert out["followup"]["outcome"] == "changed" and out["followup"]["attempts"] == 1


def _reread(monkeypatch, reply):
    call = server._bridge.call

    def patched(method, params=None, **kwargs):
        if method == "get_tracks":
            return reply(call(method, params, **kwargs))
        return call(method, params, **kwargs)

    monkeypatch.setattr(server._bridge, "call", patched)


def test_another_set_generation_never_promotes(unrouted, monkeypatch):
    unrouted.ticks = [_routes_arrive]
    _reread(monkeypatch, lambda read: {**read, "generation": read["generation"] + 1})
    out = create()
    _kept(out, unrouted)
    assert out["followup"]["outcome"] == "changed"


def _down(_read):
    raise BridgeError("Timeout", "C:/private/path", may_have_applied=False)


@pytest.mark.parametrize("reply", [_down, lambda _read: {"tracks": "?"}])
def test_an_unavailable_reread_keeps_the_receipt(unrouted, monkeypatch, reply):
    unrouted.ticks = [_routes_arrive]
    _reread(monkeypatch, reply)
    out = create()
    _kept(out, unrouted)
    followup = out["followup"]
    assert followup["outcome"] == "unavailable" and followup["attempts"] == 1
    assert "private" not in str(followup)


def test_other_problems_are_never_reread(unrouted, monkeypatch):
    unrouted.joins = False
    _reread(monkeypatch, lambda _read: pytest.fail("re-read after a stopped run"))
    out = create()
    assert out["status"] == "partial" and out["stopped_at"] == 1 and "followup" not in out
