"""Routing diagnostics in get_tracks and the routing warnings of the delete confirmation."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "remote_script"))

from AbletonLiveMCP import dom_common  # noqa: E402
from abletonlivemcp import server  # noqa: E402
from AbletonLiveMCP.handlers import make_dispatch  # noqa: E402
from abletonlivemcp.models_control import StructTarget  # noqa: E402
from AbletonLiveMCP.safety import Safety  # noqa: E402
from abletonlivemcp.tools import tracks as track_tools  # noqa: E402


class Route:
    def __init__(self, name, attached=None, category=None):
        self.display_name, self.attached_object = name, attached
        if category:
            self.category = category


class Send:
    def __init__(self, value=0.0):
        self.value, self.min, self.max = value, 0.0, 1.0


class Track:
    def __init__(self, name, group=None, foldable=False):
        self.name, self.group_track, self.is_foldable = name, group, foldable
        self.mute = self.solo = self.arm = False
        self.can_be_armed, self.has_midi_input = True, True
        self.current_monitoring_state, self.color_index = 1, 0
        self.devices = []
        self.mixer_device = type("Mixer", (), {})()
        self.mixer_device.sends = [Send(), Send()]
        self.input_routing_type, self.input_routing_channel = Route("No Input"), Route("")
        self.output_routing_type = Route("Group" if group else "Master")

    def listen(self, source, tap="Pre FX", monitoring=0, attached=True):
        self.input_routing_type = Route(source.name, source if attached else None)
        self.input_routing_channel = Route(tap)
        self.current_monitoring_state = monitoring


class Song:
    def __init__(self, *tracks):
        self.tracks, self.return_tracks = list(tracks), [Track("Rev")]
        self.master_track, self.scenes, self.cue_points = Track("Master"), [], []


def bridge(*tracks):
    song = Song(*tracks)
    return make_dispatch(lambda: song, object(), Safety(lambda: song, policy=lambda: False))


def diagnose(*tracks):
    out = bridge(*tracks)("get_tracks", {"include": ["diagnostics"]})
    return [r["diagnostics"] for r in out["tracks"]]


def codes(diag):
    return [i["code"] for i in diag["issues"]]


def test_muted_source_reports_only_active_pre_fx_consumers_as_in_use():
    source, on, off, post = Track("Src"), Track("On"), Track("Off"), Track("Post")
    source.mute = True
    on.listen(source)
    off.listen(source, monitoring=2)
    post.listen(source, tap="Post FX")
    diag = diagnose(source, on, off, post)[0]
    assert [(c["track"], c["pre_fx"], c["active"]) for c in diag["consumers"]] == [
        (1, True, True),
        (2, True, False),
        (3, False, True),
    ]
    assert codes(diag) == ["muted_source_in_use"]
    assert "[1]" in diag["issues"][0]["message"]


def test_auto_monitoring_is_active_only_when_armed():
    source, auto = Track("Src"), Track("Auto")
    auto.listen(source, monitoring=1)
    assert diagnose(source, auto)[0]["consumers"][0]["active"] is False
    auto.arm = True
    assert diagnose(source, auto)[0]["consumers"][0]["active"] is True


def test_shared_names_resolve_by_attached_object_else_are_marked_ambiguous():
    a, b, user = Track("Bass"), Track("Bass"), Track("User")
    user.listen(b)
    first, second = diagnose(a, b, user)[:2]
    assert codes(first) == codes(second) == ["ambiguous_name"]
    assert first["consumers"] == [] and "ambiguous" not in second["consumers"][0]
    user.listen(b, attached=False)
    first, second = diagnose(a, b, user)[:2]
    assert first["consumers"][0]["ambiguous"] and second["consumers"][0]["ambiguous"]


def test_external_input_named_like_a_track_is_not_a_consumer():
    source, user = Track("Ext. In"), Track("User")
    user.input_routing_type = Route("Ext. In", category="external")
    assert diagnose(source, user)[0]["consumers"] == []


def test_sends_only_distinguishes_sends_down_from_active():
    down, up = Track("Down"), Track("Up")
    down.output_routing_type = up.output_routing_type = Route("Sends Only")
    up.mixer_device.sends[1].value = 0.4
    a, b = diagnose(down, up)[:2]
    assert codes(a) == ["sends_only_silent"] and a["output"]["active_sends"] == []
    assert codes(b) == ["sends_only_active"] and b["output"]["active_sends"] == [1]


@pytest.mark.parametrize("route", [Route("No Output"), Route("Gone", category="invalid")])
def test_missing_output(route):
    track = Track("T")
    track.output_routing_type = route
    assert codes(diagnose(track)[0]) == ["missing_output"]


def test_unreadable_output_is_unknown_not_missing():
    track = Track("T")
    del track.output_routing_type
    diag = diagnose(track)[0]
    assert diag["output"] == {"state": "unknown"} and diag["issues"] == []


def test_group_bypass_ignores_a_route_that_still_reaches_the_group():
    group = Track("DRUMS", foldable=True)
    kick, layer, stray = Track("Kick", group), Track("Layer", group), Track("Stray", group)
    layer.output_routing_type = Route("Kick", kick)
    stray.output_routing_type = Route("Master")
    diags = diagnose(group, kick, layer, stray)
    assert [codes(d) for d in diags[:4]] == [[], [], [], ["group_bypass"]]
    assert diags[1]["output"]["state"] == "group" and diags[2]["output"]["track"] == 1


def test_healthy_set_returns_and_master_have_no_issues():
    assert all(d["issues"] == [] for d in diagnose(Track("A"), Track("B")))


# ---- delete confirmation -------------------------------------------------------------------


def plan(monkeypatch, dispatch, *targets):
    monkeypatch.setattr(server, "_call", dispatch)
    rows = [StructTarget(kind="track", track=i, expect_name=n) for i, n in targets]
    return track_tools._plan_delete({"targets": rows}).lines


def test_delete_plan_warns_about_consumers_and_feeders(monkeypatch):
    source, lead, sub = Track("Src"), Track("Lead"), Track("Sub")
    lead.listen(source)
    sub.output_routing_type = Route("Src", source)
    d = bridge(source, lead, sub)
    (line,) = plan(monkeypatch, d, (0, "Src"))
    assert "WARNING" in line and "track 1 'Lead' takes input from it (Pre FX, active)" in line
    assert "track 2 'Sub' outputs into it" in line
    (line,) = plan(monkeypatch, d, (1, "Lead"))
    assert line == "track 'Lead' (track 1); device sidechains not checked"


def test_delete_plan_leaves_out_tracks_deleted_together(monkeypatch):
    source, lead = Track("Src"), Track("Lead")
    lead.listen(source)
    lines = plan(monkeypatch, bridge(source, lead), (0, "Src"), (1, "Lead"))
    assert not any("WARNING" in line for line in lines)


def test_deleting_a_group_counts_consumers_of_its_members(monkeypatch):
    group = Track("BUS", foldable=True)
    member, outside = Track("Member", group), Track("Outside")
    outside.listen(member)
    (line,) = plan(monkeypatch, bridge(group, member, outside), (0, "BUS"))
    assert "track 2 'Outside'" in line and "'Member'" not in line


def test_a_failed_scan_is_said_and_never_blocks_the_reference(monkeypatch):
    def broken(_rows):
        raise RuntimeError("native")

    monkeypatch.setattr(dom_common, "route_dependents", broken)
    (line,) = plan(monkeypatch, bridge(Track("Src")), (0, "Src"))
    assert "were not checked" in line


def test_plain_ref_issue_does_not_scan_routing():
    d = bridge(Track("Src"))
    (row,) = d("ref_issue", {"targets": [{"kind": "track", "track": 0}]})["refs"]
    assert "dependencies" not in row
