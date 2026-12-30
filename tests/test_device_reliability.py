"""Device reliability: misplaced chain loads and what a plugin's exposed settings can prove.

Offline only: the fake Live and scripted bridge come from ``test_devices_v2``.
"""

import json

import pytest

import test_devices_v2 as fakes
from AbletonLiveMCP import devices_placement
from abletonlivemcp import server
from abletonlivemcp.tools import devices as device_tools
from abletonlivemcp.tools import devices_advanced as extras_tools

D, Ch = fakes.D, fakes.Ch
env, host = fakes.env, fakes.host  # shared fixtures


def _record(d, op):
    return d("operation", {"operation": op["operation"]})


def _chain_load(d, path, **extra):
    return fakes._load(
        d, "chain", "return:0", "audio_effects", "Reverb", path, append=True, **extra
    )


# ---- misplacement ----------------------------------------------------------------------------


def test_chain_load_landing_on_the_parent_track_reports_expected_and_observed(env):
    song, app, d = env
    fakes.with_rack(song)
    parent = song.return_tracks[0]
    app.browser.hook = lambda item: parent.devices.append(D(item.name))
    op = _chain_load(d, [0, 0])
    d.operations.tick()
    rec = _record(d, op)
    assert rec["state"] == "unknown" and rec["reason"] == "landed_outside_target"
    assert rec["applied"] is None and rec["may_have_applied"] is True
    result = rec["result"]
    assert result["code"] == "landed_outside_target"
    assert result["expected"] == {
        "container": "chain", "track": "return:0", "path": [0, 0], "device_index": 1,
    }  # fmt: skip
    assert result["observed"] == [
        {"container": "return_track", "track": "return:0", "path": [], "device_index": 1,
         "class_name": "Reverb"}
    ]  # fmt: skip
    json.dumps(rec)  # plain data only: no Live object leaks into the record
    # quarantined, left in place, and never loaded a second time
    d.operations.tick()
    assert fakes.refused(_chain_load(d, [0, 0]), "unsupported")
    assert app.browser.calls == 1 and [x.name for x in parent.devices][-1] == "Reverb"


def test_chain_load_landing_in_a_sibling_or_outer_chain_is_not_a_timeout(env):
    song, app, d = env
    inner, sibling = Ch("Target", [D("Saturator")]), Ch("Sibling")
    outer = Ch("Outer", [D("Rack", chains=[inner, sibling])])
    song.return_tracks[0].devices.append(D("Rack", chains=[outer]))
    app.browser.hook = lambda item: outer.devices.insert(0, D(item.name))
    op = _chain_load(d, [0, 0, 0, 0])
    d.operations.tick()
    rec = _record(d, op)
    assert rec["reason"] == "landed_outside_target"
    assert rec["result"]["expected"]["path"] == [0, 0, 0, 0]  # as addressed before the load
    observed = rec["result"]["observed"]
    assert [(o["container"], o["path"], o["device_index"]) for o in observed] == [
        ("chain", [0, 0], 0)
    ]


def test_owner_layout_change_without_a_new_device_does_not_claim_a_landing(env):
    song, app, d = env
    fakes.with_rack(song)
    parent = song.return_tracks[0]
    parent.devices.append(D("EQ Eight"))
    app.browser.hook = lambda item: parent.devices.pop()
    op = _chain_load(d, [0, 0])
    d.operations.tick()
    rec = _record(d, op)
    assert rec["state"] == "unknown" and rec["reason"] == "layout_changed"
    assert rec["result"]["observed"] == []
    assert fakes.refused(_chain_load(d, [0, 0]), "unsupported")


def test_chain_load_on_target_is_still_ready(env):
    song, app, d = env
    _rack, inner = fakes.with_rack(song)
    app.browser.hook = lambda item: inner.devices.append(D(item.name))
    op = _chain_load(d, [0, 0])
    d.operations.tick(), d.operations.tick()
    rec = _record(d, op)
    assert rec["state"] == "ready" and rec["result"]["device_index"] == 1


# ---- group loads -----------------------------------------------------------------------------


def _group(song, at=0):
    song.tracks[at].is_foldable, song.tracks[at].devices = True, []
    return song.tracks[at]


def _group_load(d, at=0, **extra):
    return fakes._load(d, "track", at, "audio_effects", "Reverb", **extra)


@pytest.mark.parametrize(
    ("pick", "where"),
    [
        (lambda s: s.tracks[1], ("track", 1, [])),
        (lambda s: s.return_tracks[0], ("return_track", "return:0", [])),
        (lambda s: s.master_track, ("master", "master", [])),
        (lambda s: fakes.with_rack(s)[1], ("chain", "return:0", [0, 0])),
    ],
)
def test_group_load_landing_elsewhere_is_reported_and_quarantined(env, pick, where):
    song, app, d = env
    group, wrong = _group(song), pick(song)
    app.browser.hook = lambda item: wrong.devices.append(D(item.name))
    op = _group_load(d)
    d.operations.tick()
    rec = _record(d, op)
    assert rec["state"] == "unknown" and rec["reason"] == "landed_outside_target"
    assert rec["result"]["expected"] == {
        "container": "track", "track": 0, "path": [], "device_index": 0,
    }  # fmt: skip
    (seen,) = rec["result"]["observed"]
    assert (seen["container"], seen["track"], seen["path"]) == where
    assert seen["class_name"] == "Reverb" and group.devices == []
    json.dumps(rec)
    song.tracks.append(fakes.T("Other"))
    _group(song, 2)
    assert fakes.refused(_group_load(d, 2), "unsupported") and app.browser.calls == 1


def test_group_load_landing_on_a_track_live_created_is_reported(env):
    song, app, d = env
    _group(song)
    app.browser.hook = lambda item: song.tracks.append(fakes.T("New", devices=[D(item.name)]))
    op = _group_load(d)
    d.operations.tick()
    rec = _record(d, op)
    assert rec["reason"] == "landed_outside_target"
    assert rec["result"]["observed"][0]["track"] == 2


def test_removing_a_device_from_another_track_does_not_fail_a_group_load(env):
    song, app, d = env
    group = _group(song)
    song.tracks[1].devices.append(D("EQ Eight"))

    def hook(item):
        song.tracks[1].devices.pop()
        group.devices.append(D(item.name))

    app.browser.hook = hook
    op = _group_load(d)
    d.operations.tick(), d.operations.tick()
    assert _record(d, op)["state"] == "ready"


@pytest.mark.parametrize("read_first", [True, False])
def test_unknown_group_load_closes_group_loads_everywhere(env, read_first):
    song, app, d = env
    group = _group(song)
    song.tracks.append(fakes.T("Other"))
    _group(song, 2)
    app.browser.hook = lambda item: group.devices.extend([D("A"), D("B")])  # ambiguous
    op = _group_load(d)
    d.operations.tick()
    if read_first:
        assert _record(d, op)["state"] == "unknown"
        caps = d("device_capabilities", {"names": ["load.group"]})
        assert caps["load.group"]["state"] == "quarantined"
    assert fakes.refused(_group_load(d, 2), "unsupported") and app.browser.calls == 1


@pytest.mark.parametrize("ignored", ["always", "after_select_device"])
def test_load_is_refused_when_the_track_selection_is_not_observed(env, ignored):
    song, app, d = env
    group = _group(song)
    group.devices = [D("EQ Eight")]
    other = song.tracks[1]

    class Stuck(fakes.SongView):
        current = other

        @property
        def selected_track(self):
            return self.current

        @selected_track.setter
        def selected_track(self, track):
            if ignored != "always":
                self.current = track

        def select_device(self, dev):
            group.view.selected_device = dev
            self.current = other

    song.view = Stuck()
    out = _group_load(d, append=True)
    assert fakes.refused(out, "append_unverified") and app.browser.calls == 0


def test_native_error_after_a_wrong_track_landing_is_not_called_unapplied(env):
    song, app, d = env
    _group(song)

    def hook(item):
        song.tracks[1].devices.append(D(item.name))
        raise RuntimeError("late")

    app.browser.hook = hook
    op = _group_load(d)
    assert op["state"] == "pending"
    d.operations.tick()
    assert _record(d, op)["reason"] == "landed_outside_target"


def test_refused_group_load_does_not_blame_later_changes(env):
    song, app, d = env
    group = _group(song)

    def hook(_item):
        raise RuntimeError("no")

    app.browser.hook = hook
    assert fakes.refused(_group_load(d), "load_failed")
    song.tracks[1].devices.append(D("EQ Eight"))  # the person's own edit
    d.operations.tick()
    app.browser.hook = lambda item: group.devices.append(D(item.name))
    op = _group_load(d)
    d.operations.tick(), d.operations.tick()
    assert _record(d, op)["state"] == "ready"


def test_a_large_set_still_watches_rack_chains(env):
    song, app, d = env
    _group(song)
    song.tracks += [fakes.T(f"T{i}") for i in range(200)]
    _rack, inner = fakes.with_rack(song)
    app.browser.hook = lambda item: inner.devices.append(D(item.name))
    op = _group_load(d)
    d.operations.tick()
    rec = _record(d, op)
    assert rec["reason"] == "landed_outside_target"
    assert rec["result"]["observed"][0]["path"] == [0, 0]
    assert "placement_check" not in rec["result"]


def test_a_loaded_rack_does_not_use_up_the_chain_limit(env, monkeypatch):
    song, app, d = env
    monkeypatch.setattr(devices_placement, "MAX_CHAINS", 2)
    group = _group(song)
    fakes.with_rack(song)
    rack = D("Reverb", chains=[Ch("A"), Ch("B"), Ch("C")])
    app.browser.hook = lambda item: group.devices.append(rack)
    op = _group_load(d)
    d.operations.tick(), d.operations.tick()
    rec = _record(d, op)
    assert rec["state"] == "ready" and "placement_check" not in rec["result"]


def test_chains_past_the_limit_are_reported_as_unchecked(env, monkeypatch):
    song, app, d = env
    monkeypatch.setattr(devices_placement, "MAX_CHAINS", 1)
    group = _group(song)
    fakes.with_rack(song), fakes.with_rack(song)
    app.browser.hook = lambda item: group.devices.append(D(item.name))
    op = _group_load(d)
    d.operations.tick(), d.operations.tick()
    rec = _record(d, op)
    assert rec["state"] == "ready"
    assert rec["result"]["placement_check"] == {"complete": False, "chain_limit": 1}


@pytest.mark.parametrize("ending", ["ambiguous", "timeout"])
def test_an_unknown_group_load_closes_the_capability_without_a_poll(env, ending):
    song, app, d = env
    group = _group(song)
    extra = [D("A"), D("B")] if ending == "ambiguous" else []
    app.browser.hook = lambda item: group.devices.extend(extra)
    op = _group_load(d)
    if ending == "timeout":
        d.operations.prior(op["operation"]).deadline = 0
    d.operations.tick()
    caps = d("device_capabilities", {"names": ["load.group"]})  # no operation read before this
    assert caps["load.group"]["state"] == "quarantined"
    assert _record(d, op)["state"] == "unknown"


# ---- plugin visibility -----------------------------------------------------------------------


def _rows(**values):
    return [
        {"index": i, "ref": f"r{i}", "name": n, "value": v, "min": 0.0, "max": 1.0,
         "display": str(v), "is_quantized": False}
        for i, (n, v) in enumerate(values.items())
    ]  # fmt: skip


def _plugin(rows, **extras):
    head = {"name": "Serum", "class_name": "PluginDevice", "type": "instrument"}
    replies = {
        "device_parameters": lambda _p: {"device": head, "parameters": rows},
        "device_extras": {"name": "Serum", "class_name": "PluginDevice", **extras},
        "ref_issue": {"refs": [{"ref": "R", "name": "Serum"}]},
        "ref_check": {"results": [{"valid": True}]},
    }
    return replies


ON = {"Device On": 1.0}


def test_only_device_on_is_flagged_and_missing_controls_are_named(host):
    replies = _plugin(_rows(**ON), plugin_parameter_names=["Cutoff", "Env Attack"])
    row = {"index": 0, "name": "Serum", "class_name": "PluginDevice", "on": True, "parameters": 1}
    replies["device_list"] = {**fakes._owner(), "devices": [row, {**row, "parameters": 9}]}
    host(replies)
    seen = device_tools.live_get_device_parameters(0, [0])["data"]["device"]["visibility"]
    assert seen["only_device_on"] is True and seen["hidden_state"] == "not_verified"
    named = device_tools.live_get_device_parameters(0, [0], names=["Cutoff"])["data"]
    assert named["missing"] == ["Cutoff"] and named["device"]["visibility"]["only_device_on"]
    listed = device_tools.live_get_device_parameters(0)["data"]["devices"]
    assert [r.get("only_device_on", False) for r in listed] == [True, False]
    report = extras_tools.live_get_device_extras(0, [0])["data"]["visibility"]
    assert report["not_exposed"] == ["Cutoff", "Env Attack"]
    assert report["presets_available"] is False


def test_reload_comparison_covers_exposed_settings_only(host):
    replies = _plugin(_rows(**ON, Cutoff=0.4))
    host(replies)
    before = extras_tools.live_get_device_extras(0, [0])["data"]["fingerprint"]

    def compared(rows):
        replies["device_parameters"] = _plugin(rows)["device_parameters"]
        return extras_tools.live_get_device_extras(0, [0], compare_to=before)["data"]["comparison"]

    same = compared(_rows(**ON, Cutoff=0.4))
    assert same["result"] == "exposed_match" and same["hidden_state"] == "not_verified"
    reset = compared(_rows(**ON, Cutoff=0.5))
    assert reset["result"] == "exposed_differ"
    assert reset["changed"] == [{"name": "Cutoff", "before": 0.4, "after": 0.5}]
    with pytest.raises(Exception, match="compare_to"):
        extras_tools.live_get_device_extras(0, [0], compare_to="nope")


def test_a_match_on_device_on_alone_proves_nothing(host):
    host(_plugin(_rows(**ON)))
    before = extras_tools.live_get_device_extras(0, [0])["data"]["fingerprint"]
    again = extras_tools.live_get_device_extras(0, [0], compare_to=before)["data"]["comparison"]
    assert again["result"] == "inconclusive"


# ---- presets ---------------------------------------------------------------------------------


def test_preset_selection_is_refused_before_writing_when_unavailable(host):
    bridge = host(_plugin(_rows(**ON)))
    with pytest.raises(Exception, match="no presets"):
        extras_tools.live_set_device_extras(0, [0], preset_index=0)
    replies = _plugin(_rows(**ON), presets=["Init"], presets_truncated=False)
    bridge.replies = replies
    with pytest.raises(Exception, match="preset_index"):
        extras_tools.live_set_device_extras(0, [0], preset_index=1)
    assert "set_device_extras" not in [m for m, _ in bridge.calls]


def test_preset_readback_rejects_replaced_device(host):
    replies = _plugin(_rows(**ON), presets=["Init"], selected_preset_index=0)
    replies["set_device_extras"] = {"selected_preset_index": 0}
    replies["ref_check"] = {"results": [{"valid": False}]}
    host(replies)
    preset = extras_tools.live_set_device_extras(0, [0], preset_index=0)["preset"]
    assert not preset["index_verified"] and preset["settled_index"] is None
    assert preset["exposed_settings_changed"] is None


def test_preset_selection_reports_readback_and_never_claims_hidden_state(host):
    replies = _plugin(_rows(**ON, Cutoff=0.4), presets=["Init", "Warm"], selected_preset_index=0)
    unverified = ["devx.preset_select"]

    def select(observed):
        def reply(_params):
            replies["device_extras"]["selected_preset_index"] = observed
            replies["device_parameters"] = _plugin(_rows(**ON, Cutoff=0.9))["device_parameters"]
            return {"selected_preset_index": 1, "unverified": unverified}

        return reply

    replies["set_device_extras"] = select(1)
    host(replies)
    preset = extras_tools.live_set_device_extras(0, [0], preset_index=1)["preset"]
    assert preset["previous_index"] == 0 and preset["index_verified"] is True
    assert preset["exposed_settings_changed"] is True and preset["hidden_state"] == "not_verified"
    replies["set_device_extras"] = select(0)  # Live kept the old preset
    out = extras_tools.live_set_device_extras(0, [0], preset_index=1)
    assert out["preset"]["index_verified"] is False

    def lost(_params):
        raise server.BridgeError("timeout", "gone")

    def select_then_lose(_params):
        replies["device_parameters"] = lost
        return {"selected_preset_index": 1, "unverified": unverified}

    replies["set_device_extras"] = select_then_lose
    out = extras_tools.live_set_device_extras(0, [0], preset_index=1)  # receipt survives
    assert out["selected_preset_index"] == 1
    assert out["preset"]["exposed_settings_changed"] is None
