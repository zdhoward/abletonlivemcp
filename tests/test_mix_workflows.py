"""live_plan_mix: engineering terms become real chain plans or honest group advice, no writes.

`Bridge` is a scripted `BridgeClient.call` holding a small track list. The chain planner, the plan
store and live_build_chain are the production ones.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from abletonlivemcp import chain, engineering, server
from abletonlivemcp.tools import workflows
from abletonlivemcp.tools.chain import live_build_chain, live_plan_chain

READS = {
    "get_tracks", "session_info", "device_list", "browser_list", "device_capabilities",
    "ref_issue", "ref_check",
}  # fmt: skip
BROWSER = ("Audio Effect Rack", "EQ Eight", "Glue Compressor", "Utility")
BYPASS = {"code": "group_bypass", "message": "does not pass through its group"}


def track(name, kind="audio", group=None, devices=(), issues=()):
    output = "Group" if group is not None else "Main"
    return {
        "output_routing": {"type": output, "channel": "Track In", "available": []},
        "name": name, "kind": kind, "group": group,
        "devices": [{"index": i, "name": n, "class_name": n} for i, n in enumerate(devices)],
        "diagnostics": {"issues": list(issues)},
    }  # fmt: skip


class Bridge:
    def __init__(self):
        self.calls = []
        self.generation = 7
        self.refs = {}
        self.on_read = None  # called after each get_tracks page, to change the Set mid-read
        self.tracks = {
            0: track("Vox"),
            1: track("Drums", "group"),
            2: track("Kick", group=1),
            3: track("Snare", group=1),
            4: track("Bass"),
            5: track("Keys", "midi"),
            "return:0": track("Verb", "return"),
            "master": track("Main", "master"),
        }

    def call(self, method, params=None):
        self.calls.append(method)
        return getattr(self, f"_{method}")(params or {})

    def _get_tracks(self, p):
        """As the Remote Script pages: at most 200 regular tracks, or the listed selectors."""
        wanted = p.get("tracks")
        if wanted is None:
            wanted = [t for t in self.tracks if not isinstance(t, int) or t < 200]
        else:
            assert 1 <= len(wanted) <= 200
        reply = {
            "generation": self.generation,
            "track_count": sum(isinstance(t, int) for t in self.tracks),
            "return_count": 1,
            "tracks": [{"track": t, **copy.deepcopy(self.tracks[t])} for t in wanted],
        }
        if self.on_read:
            self.on_read()
        return reply

    def _ref_issue(self, p):
        assert 1 <= len(p["targets"]) <= 64
        out = []
        for item in p["targets"]:
            ref = f"ref{len(self.refs)}"
            self.refs[ref] = (item["track"], self.tracks[item["track"]])
            out.append({"kind": item["kind"], "ref": ref, "name": self.refs[ref][1]["name"]})
        return {"generation": self.generation, "refs": out}

    def _ref_check(self, p):
        assert 1 <= len(p["refs"]) <= 64
        rows = [self.refs[item["ref"]] for item in p["refs"]]
        return {
            "generation": self.generation,
            "results": [{"valid": self.tracks.get(t) is row} for t, row in rows],
        }

    def _session_info(self, _p):
        return {"generation": self.generation}

    def _device_list(self, p):
        row = self.tracks[p["track"]]
        kind = {"return": "return_track", "master": "master"}.get(row["kind"], "track")
        instruments = ("Operator",)
        return {
            "owner": {
                "kind": kind, "name": row["name"], "has_midi_input": row["kind"] == "midi",
                "is_group": row["kind"] == "group",
            },
            "devices": [
                {**d, "type": "instrument" if d["name"] in instruments else "audio_effect"}
                for d in row["devices"]
            ],
        }  # fmt: skip

    def _browser_list(self, _p):
        return {"items": [{"name": n} for n in BROWSER]}

    def _device_capabilities(self, p):
        return {n: {"state": "unverified"} for n in p["names"]}


@pytest.fixture
def live(monkeypatch):
    bridge = Bridge()
    monkeypatch.setattr(server._bridge, "call", bridge.call)
    monkeypatch.setattr(server, "_plans", chain.PlanStore())
    yield bridge
    assert set(bridge.calls) <= READS  # planning never writes, whatever the outcome


def plan(task, **kw):
    reply = workflows.live_plan_mix(task, **kw)
    assert reply["provenance"] == "live_object_text_untrusted"
    return reply["data"]


@pytest.mark.parametrize(
    ("task", "settings", "device", "params"),
    [
        (
            "HPF", {"frequency_hz": 80}, "EQ Eight",
            {
                "1 Filter On A": True, "1 Filter Type A": "High Pass 12dB",
                "1 Frequency A": "80 Hz",
            },
        ),
        (
            "high cut", {"frequency_hz": 12000}, "EQ Eight",
            {
                "8 Filter On A": True, "8 Filter Type A": "Low Pass 12dB",
                "8 Frequency A": "12000 Hz",
            },
        ),
        ("gain trim", {"gain_db": -3.5}, "Utility", {"Gain": "-3.5 dB"}),
        (
            "glue compression",
            {"threshold_db": -18, "ratio": 2, "attack_ms": 30, "release_s": "auto", "makeup_db": 1},
            "Glue Compressor",
            {
                "Threshold": "-18 dB", "Ratio": {"raw": 0}, "Attack": {"raw": 6},
                "Release": {"raw": 6}, "Makeup": "1 dB",
            },
        ),
        ("bus compression", {"threshold_db": -10}, "Glue Compressor", {"Threshold": "-10 dB"}),
    ],
)  # fmt: skip
def test_insert_terms_become_stored_chain_plans(live, task, settings, device, params):
    out = plan(task, track=0, expect_name="Vox", settings=settings)
    stage = out["plan"]["stages"][0]
    assert (out["status"], stage["device"], stage["params"]) == ("ready", device, params)
    step = out["next"][0]
    assert step["tool"] == "live_build_chain"
    assert step["args"] == {"plan_id": out["plan"]["plan_id"]}
    stored = server._plans.peek(step["args"]["plan_id"])
    assert stored.mode == "chain" and stored.target.track == 0


def test_the_plan_id_is_the_one_live_build_chain_checks(live, monkeypatch):
    monkeypatch.setattr(server, "_writable", lambda *_a: None)
    out = plan("low cut", track=0, settings={"frequency_hz": 80})
    live.generation += 1
    with pytest.raises(server.ToolFailure, match="changed since planning"):
        live_build_chain(**out["next"][0]["args"])


def test_planned_parameters_exist_on_the_measured_devices():
    path = Path(__file__).resolve().parents[1] / "docs/data/stock-params-live-12.2.json"
    if not path.exists():
        pytest.skip("measured parameter data is not published")
    measured = json.loads(path.read_text(encoding="utf-8"))["devices"]
    full = {
        "low_cut": {"frequency_hz": 80},
        "high_cut": {"frequency_hz": 9000},
        "gain_trim": {"gain_db": 1},
        "glue_compression": {
            "threshold_db": -9, "ratio": 4, "attack_ms": 1, "release_s": 0.6, "makeup_db": 1,
        },
    }  # fmt: skip
    for kind, given in full.items():
        stage = workflows._stage(kind, given)
        rows = {p["name"]: p for p in measured[stage["device"]]}
        for name, value in stage["params"].items():
            row = rows[name]
            if isinstance(value, dict):  # these choices are the device defaults, by position
                assert value["raw"] == row["value"]


@pytest.mark.parametrize(
    ("task", "kw", "code"),
    [
        ("low cut", {"track": 0}, "missing_setting"),
        ("low cut", {"track": 0, "settings": {"frequency_hz": 80, "gain_db": 1}}, "invalid_set"),
        ("low cut", {"settings": {"frequency_hz": 80}}, "missing_target"),
        ("low cut", {"track": 9, "settings": {"frequency_hz": 80}}, "not_found"),
        (
            "low cut", {"track": 0, "expect_name": "Bass", "settings": {"frequency_hz": 80}},
            "name_mismatch",
        ),
        ("trim", {"track": 5, "settings": {"gain_db": 1}}, "wrong_target"),
        ("trim", {"track": 0, "members": [2], "settings": {"gain_db": 1}}, "invalid_setting"),
        ("glue", {"track": 0}, "unsupported_task"),
        (
            "glue compression", {"track": 0, "settings": {"threshold_db": -9, "ratio": 3}},
            "invalid_setting",
        ),
        ("sidechain", {"track": 0}, "unsupported_task"),
        ("Drum Buss", {"track": 0}, "unsupported_task"),
        ("mix bus", {"track": "master"}, "wrong_target"),
        ("mix bus", {"track": "return:0"}, "wrong_target"),
        ("drum bus", {"track": 1, "members": [0]}, "wrong_target"),
        ("drum bus", {"members": [2, 42]}, "not_found"),
        ("drum bus", {"members": [2], "append": True}, "invalid_setting"),
        ("drum bus", {"expect_name": "Drums"}, "missing_target"),
    ],
)  # fmt: skip
def test_refusals(live, task, kw, code):
    with pytest.raises(server.ToolFailure, match=code):
        plan(task, **kw)
    assert not server._plans._plans


def test_occupied_target_names_its_devices_and_append_warns_about_gain_position(live):
    live.tracks[0] = track("Vox", devices=["Saturator"])
    with pytest.raises(server.ToolFailure, match=r"occupied.*Saturator.*append=true"):
        plan("trim", track=0, settings={"gain_db": -3})
    out = plan("trim", track=0, settings={"gain_db": -3}, append=True)
    assert out["status"] == "review" and "not their input" in out["warnings"][0]
    assert out["plan"]["target"]["devices"] == ["Saturator"]


def test_midi_track_with_an_instrument_and_main_are_accepted(live):
    live.tracks[5] = track("Keys", "midi", devices=["Operator"])
    out = plan("low cut", track=5, settings={"frequency_hz": 40}, append=True)
    assert out["plan"]["target"]["kind"] == "midi_track"
    out = plan("glue compression", track="master", settings={"threshold_db": -6})
    assert out["plan"]["target"]["kind"] == "master"


def test_a_set_that_changes_while_planning_is_refused(live, monkeypatch):
    monkeypatch.setattr(live, "_session_info", lambda _p: {"generation": 8})
    with pytest.raises(server.ToolFailure, match="target_changed"):
        plan("low cut", track=0, settings={"frequency_hz": 80})


def test_group_insert_without_capability_never_moves_to_members(live, monkeypatch):
    monkeypatch.setattr(live, "_device_capabilities", lambda p: {})
    with pytest.raises(server.ToolFailure, match="Do not put it on the members") as exc:
        plan("glue compression", track=1, settings={"threshold_db": -12})
    assert "Glue Compressor" in str(exc.value)
    assert not server._plans._plans


def test_group_insert_plans_with_membership(live):
    out = plan("glue compression", track=1, settings={"threshold_db": -12})
    assert out["plan"]["target"]["kind"] == "group"
    assert out["status"] == "ready" and out["plan"]["target"]["track"] == 1
    assert [m["track"] for m in out["group"]["members"]] == [2, 3]
    live.tracks[3]["diagnostics"]["issues"] = [BYPASS]
    out = plan("glue compression", track=1, settings={"threshold_db": -12})
    assert out["status"] == "review" and "[3] bypass" in out["warnings"][0]


@pytest.mark.parametrize("kw", [{"members": [2, 3]}, {"track": 1}, {"name": "drums"}])
def test_bus_reuses_the_matching_group(live, kw):
    out = plan("drum bus", **kw)
    assert (out["status"], out["group"]["track"], out["plan"]) == ("reuse", 1, None)
    assert out["next"][0]["args"] == {"track": 1, "expect_name": "Drums"}


def test_bus_reports_extra_members_and_bypass(live):
    live.tracks[2]["diagnostics"]["issues"] = [BYPASS]
    out = plan("drum bus", members=[2])
    assert out["status"] == "review"
    assert "[3]" in out["warnings"][0] and "group_bypass" in out["warnings"][1]


def test_unknown_group_route_needs_review_and_invalidates_preview(live):
    live.tracks[2]["diagnostics"]["issues"] = [{"code": "group_route_unknown"}]
    out = plan("gain trim", track=1, settings={"gain_db": -3})
    assert out["status"] == "review" and "group_route_unknown" in out["warnings"][0]
    live.tracks[2]["diagnostics"]["issues"] = []
    with pytest.raises(chain.ChainError, match="changed since planning"):
        chain.verify_target(server._call, server._plans.peek(out["plan"]["plan_id"]))


def test_bus_sees_nested_groups(live):
    live.tracks[4] = track("Tops", "group", group=1)
    live.tracks[6] = track("Hat", group=4)
    out = plan("drum bus", members=[2, 3, 6])
    assert (out["status"], out["group"]["track"]) == ("reuse", 1)
    assert plan("drum bus", members=[2, 3, 4])["status"] == "reuse"
    assert plan("drum bus", members=[6])["group"]["track"] == 4


def test_existing_tracks_need_manual_grouping(live):
    out = plan("submix", members=[0, 4], name="Band")
    assert out["status"] == "manual" and out["group"] is None
    assert "0 'Vox', 4 'Bass'" in out["manual_steps"][0] and "'Band'" in out["manual_steps"][1]
    assert [s["tool"] for s in out["next"]] == ["live_get_tracks"]
    mixed = plan("submix", members=[0, 2])
    assert "already inside group 1" in mixed["warnings"][0]


def test_one_existing_track_is_grouped_by_hand_never_used_as_a_seed(live):
    out = plan("vocal bus", track=0, name="Vocals")
    assert out["status"] == "manual" and "0 'Vox'" in out["manual_steps"][0]
    assert "live_create_group" not in [s["tool"] for s in out["next"]]


def _register(monkeypatch, fn):
    spec = SimpleNamespace(fn=fn, toolset="core")
    monkeypatch.setitem(server.SPECS, "live_create_group", spec)


def test_new_group_offers_an_empty_seed_group_with_registered_fields_only(live, monkeypatch):
    def current(seed_track, expect_name, name, members, dry_run=False):
        """The registered field names."""

    def renamed(seed, title):
        """A tool whose fields differ from the ones known here."""

    _register(monkeypatch, current)
    step = plan("vocal bus", name="Vocals")["next"][0]
    assert step["seeds"] == [] and step["args"] is None  # Drums holds two tracks

    live.tracks[6] = track("Seed", "group")
    live.tracks[7] = track("Empty", group=6)
    step = plan("vocal bus", name="Vocals")["next"][0]
    assert step["args"] == {
        "seed_track": 6, "expect_name": "Seed", "name": "Vocals", "dry_run": True,
    }  # fmt: skip
    assert step["missing"] == ["members"] and step["available"] is True

    _register(monkeypatch, renamed)
    step = plan("vocal bus", name="Vocals")["next"][0]
    assert step["args"] is None and step["missing"] == ["seed", "title"]

    monkeypatch.delitem(server.SPECS, "live_create_group")
    step = plan("vocal bus", name="Vocals")["next"][0]
    assert step["available"] is False and step["args"] is None and step["seeds"]

    live.tracks[7] = track("Empty", group=6, devices=["Utility"])
    assert plan("vocal bus", name="Vocals")["next"][0]["seeds"] == []


def test_unknown_bus_lists_candidates_instead_of_choosing(live):
    out = plan("mix bus")
    assert out["status"] == "needs_input"
    assert [g["track"] for g in out["candidates"]] == [1]
    live.tracks[6] = track("Drums", "group")
    assert len(plan("mix bus", name="Drums")["candidates"]) == 2


def test_every_workflow_term_is_known_to_the_vocabulary():
    for kind in workflows.SETTINGS:
        aliases = [a for t in engineering.TERMS for a in t[0].split("|")]
        assert any(engineering.workflow(a) == kind for a in aliases), kind


# ---- Sets larger than one get_tracks page ----------------------------------------------------


@pytest.fixture
def large(live):
    """460 regular tracks; the group Late (430) holds 431 and 432."""
    for i in range(6, 460):
        live.tracks[i] = track(f"T{i}")
    live.tracks[430] = track("Late", "group")
    live.tracks[431] = track("Late kick", group=430)
    live.tracks[432] = track("Late snare", group=430)
    return live


def test_groups_and_targets_past_the_first_page_are_found(large):
    out = plan("drum bus", members=[431, 432])
    assert (out["status"], out["group"]["track"]) == ("reuse", 430)
    assert plan("mix bus", name="Late")["group"]["track"] == 430
    assert [g["track"] for g in plan("mix bus")["candidates"]] == [1, 430]
    assert plan("low cut", track=459, settings={"frequency_hz": 80})["status"] == "ready"
    out = plan("glue compression", track=430, settings={"threshold_db": -12})
    assert [m["track"] for m in out["group"]["members"]] == [431, 432]


def test_a_group_with_members_on_two_pages_is_complete(large):
    large.tracks[198] = track("Wide", "group")
    for i in range(199, 270):
        large.tracks[i]["group"] = 198
    out = plan("glue compression", track=198, settings={"threshold_db": -12})
    assert [m["track"] for m in out["group"]["members"]] == list(range(199, 270))


@pytest.mark.parametrize("change", ["generation", "count", "move"])
def test_a_set_that_changes_between_pages_is_refused(large, change):
    def edit():
        large.on_read = None
        if change == "generation":
            large.generation += 1
        elif change == "count":
            del large.tracks[459]
        else:  # the count stays the same, but page one is now out of date
            large.tracks[2], large.tracks[4] = track("Bass"), track("Kick", group=1)

    large.on_read = edit
    with pytest.raises(server.ToolFailure, match="target_changed"):
        plan("mix bus")


@pytest.mark.parametrize(
    "change",
    [
        lambda row: row["output_routing"].update(type="Main"),
        lambda row: row["output_routing"].update(channel="Kick-Drum Rack"),
        lambda row: row.update(input_routing={"type": "Bass", "channel": "Post FX"}),
        lambda row: row["diagnostics"].update(output={"state": "track", "track": 4}),
        lambda row: row["diagnostics"]["issues"].append(BYPASS),
    ],
    ids=["output", "channel", "input", "destination", "bypass"],
)
def test_routing_that_changes_between_pages_is_refused(large, change):
    def edit():
        large.on_read = None
        change(large.tracks[2])  # on page one, which was already read

    large.on_read = edit
    with pytest.raises(server.ToolFailure, match="target_changed"):
        plan("mix bus")


# ---- a group plan is only valid for the signal path it was reviewed with ----------------------


def _reroute(live):
    live.tracks[2]["output_routing"]["type"] = "Main"


def _feed(live):
    live.tracks[0]["diagnostics"]["output"] = {"state": "track", "track": 1}


@pytest.mark.parametrize(
    "change",
    [
        lambda live: live.tracks[4].update(group=1),  # Bass joins Drums
        lambda live: live.tracks[3].update(group=None),
        lambda live: live.tracks[3].update(name="Clap"),
        lambda live: live.tracks.update({3: track("Snare", group=1)}),  # another track, same look
        lambda live: live.tracks.update({1: track("Drums", "group")}),
        _reroute,
        lambda live: live.tracks[2]["diagnostics"]["issues"].append(BYPASS),
        _feed,
    ],
    ids=["join", "leave", "rename", "member-swap", "group-swap", "reroute", "bypass", "feed"],
)
def test_a_changed_group_invalidates_its_plan(live, monkeypatch, change):
    monkeypatch.setattr(server, "_writable", lambda *_a: None)
    settings = {"threshold_db": -12}
    out = plan("glue compression", track=1, settings=settings)
    change(live)
    with pytest.raises(server.ToolFailure, match="changed since planning"):
        live_build_chain(out["plan"]["plan_id"])
    again = plan("glue compression", track=1, settings=settings)
    assert again["plan"]["plan_id"] != out["plan"]["plan_id"]  # a fresh review, not the stale one
    chain.verify_target(server._call, server._plans.peek(again["plan"]["plan_id"]))


def test_changes_outside_the_group_keep_its_plan(live):
    out = plan("glue compression", track=1, settings={"threshold_db": -12})
    live.tracks[0]["name"] = "Lead vox"
    live.tracks[4]["output_routing"]["type"] = "Sends Only"
    chain.verify_target(server._call, server._plans.peek(out["plan"]["plan_id"]))


def test_a_nested_member_change_invalidates_the_outer_group_plan(live):
    live.tracks[4] = track("Tops", "group", group=1)
    live.tracks[6] = track("Hat", group=4)
    out = live_plan_chain(1, [{"device": "Utility"}])
    live.tracks[6]["group"] = None
    with pytest.raises(chain.ChainError, match="changed since planning"):
        chain.verify_target(server._call, server._plans.peek(out["plan_id"]))


def test_membership_that_changes_between_preview_and_plan_is_refused(live):
    def edit():
        live.on_read = None
        live.tracks[4]["group"] = 1

    live.on_read = edit
    with pytest.raises(server.ToolFailure, match="target_changed") as exc:
        plan("glue compression", track=1, settings={"threshold_db": -12})
    assert "by hand" not in str(exc.value)


def test_group_changes_after_preflight_refuse_first_load(live):
    out = live_plan_chain(1, [{"device": "Utility"}])
    planned = server._plans.peek(out["plan_id"])
    ref = chain.verify_target(server._call, planned)
    live.tracks[4]["group"] = 1
    result = chain.execute(server._call, planned, ref)
    assert result.stages[0].reason == "target_changed"
    assert "load_device" not in live.calls


def test_a_group_plan_lists_its_signal_path_without_references(live):
    out = live_plan_chain(1, [{"device": "Utility"}])
    assert [r["track"] for r in out["signal_path"]] == [1, 2, 3]
    assert not any(ref in json.dumps(out) for ref in live.refs)
    assert "signal_path" not in live_plan_chain(0, [{"device": "Utility"}])


def test_a_group_can_plan_an_audio_rack_with_the_same_guard(live):
    with pytest.raises(server.ToolFailure, match="one or more audio effects"):
        live_plan_chain(1, rack={"groups": []})
    live.tracks[1]["devices"] = track("", devices=["EQ Eight", "Utility"])["devices"]
    out = live_plan_chain(1, rack={"groups": [{"macro": 1, "label": "Tone"}]})
    assert (out["mode"], out["target"]["kind"]) == ("fx_rack", "group")
    assert "load.group" in out["unverified"]
    live.tracks[4]["group"] = 1
    with pytest.raises(chain.ChainError, match="changed since planning"):
        chain.verify_target(server._call, server._plans.peek(out["plan_id"]))
