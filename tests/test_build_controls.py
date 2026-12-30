"""Control roles resolved on the loaded device, and builds that keep their group references.

`GroupLive` keeps the Remote Script's rules that matter here: a bounded LRU of references, reads
that issue one reference per parameter unless told not to, and refusals for evicted ones.
"""

from __future__ import annotations

import collections
import copy

import pytest

from abletonlivemcp import bridge, chain
from abletonlivemcp.bridge import BridgeError
from abletonlivemcp.chain import ChainError

MAX_REFS = 1024  # safety.MAX_REFS
PAGE = 128  # dom_devices.PARAM_PAGE


def row(name, display="0.00 dB", index=0, **kw):
    base = {"index": index, "name": name, "value": 0.0, "min": -1.0, "max": 1.0}
    return {**base, "is_quantized": False, "is_enabled": True, "display": display, **kw}


# ---- control roles ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["Gain", "Output"])
def test_utility_gain_resolves_to_whichever_control_the_device_exposes(name):
    params = [row("Balance", "C"), row(name, index=1)]
    assert chain.resolve_parameter(params, "gain", "StereoGain")["name"] == name


def test_an_exact_name_wins_over_the_role():
    params = [row("Output"), row("Gain", index=1)]
    assert chain.resolve_parameter(params, "Gain", "StereoGain")["index"] == 1
    assert chain.resolve_parameter(params, "Output", "StereoGain")["index"] == 0


@pytest.mark.parametrize(
    ("params", "device"),
    [
        ([row("Output")], "Compressor2"),  # never an alias on another device
        ([row("Output")], None),  # nor when the class is unknown
        ([row("Output"), row("Output", index=1)], "StereoGain"),
        ([row("Gain"), row("Gain", index=1), row("Output", index=2)], "StereoGain"),
        ([row("Output", "50 %")], "StereoGain"),
        ([row("Output", "On", is_quantized=True)], "StereoGain"),
        ([row("Output Gain")], "StereoGain"),
    ],
    ids=["other-class", "no-class", "two-outputs", "two-gains", "unit", "switch", "similar"],
)
def test_the_gain_role_refuses_anything_unproven(params, device):
    with pytest.raises(ChainError, match="no unique parameter 'Gain'"):
        chain.resolve_parameter(params, "Gain", device)


# ---- builds on a group -----------------------------------------------------------------------


class GroupLive:
    """A Group Track with one member. Devices are {class_name: [parameter rows]}."""

    def __init__(self, devices=(), library=None):
        self.library = library or {}
        self.top = [self._device(n) for n in devices]
        self.chain = None  # devices inside the rack once it has a chain
        self.refs = collections.OrderedDict()
        self.writes = []
        self.count = 0

    def _device(self, name):
        rows = copy.deepcopy(self.library.get(name, [row("Device On", "On", is_quantized=True)]))
        return {"name": name, "params": rows}

    def issue(self, *what):
        self.count += 1
        ref = f"r{self.count}"
        self.refs[ref] = what
        while len(self.refs) > MAX_REFS:
            self.refs.popitem(last=False)
        return ref

    def call(self, method, p=None):
        reply = getattr(self, f"_{method}")(p or {})
        try:  # the bridge frames every reply: one over its JSON node cap never arrives
            bridge._validate({"id": "x", "ok": True, "result": reply})
        except ValueError as exc:
            raise BridgeError("ReplyTooLarge", str(exc), may_have_applied=True) from exc
        return reply

    def _at(self, path):
        return self.top[path[0]] if len(path) == 1 else self.chain[path[2]]

    def _session_info(self, _p):
        return {"generation": 7}

    def _get_tracks(self, _p):
        main = {"type": "Main", "channel": "Track In"}
        tracks = [
            {"track": 0, "name": "Drums", "kind": "group", "group": None, "output_routing": main},
            {"track": 1, "name": "Kick", "kind": "audio", "group": 0, "output_routing": main},
        ]
        return {"generation": 7, "track_count": 2, "return_count": 0, "tracks": tracks}

    def _device_list(self, p):
        rows = [
            {
                "index": i, "name": d["name"], "class_name": d["name"], "type": "audio_effect",
                "parameters": len(d["params"]),
            }
            for i, d in enumerate(self.chain if p.get("path") else self.top)
        ]  # fmt: skip
        owner = {"kind": "track", "name": "Drums", "has_midi_input": False, "is_group": True}
        return {"owner": owner, "container_name": "Drums", "devices": rows}

    def _browser_list(self, _p):
        return {"items": [{"name": n} for n in ("Audio Effect Rack", *self.library)]}

    def _device_capabilities(self, p):
        return {n: {"state": "supported"} for n in p["names"]}

    def _ref_issue(self, p):
        out = []
        for t in p["targets"]:
            name = {0: "Drums", 1: "Kick"}[t["track"]]
            what = (t["kind"], t["track"])
            if t["kind"] == "param":
                q = self._at(t["path"])["params"][t["parameter"]]
                what, name = ("param", q), q["name"]
            elif t["kind"] == "device":
                what, name = ("device", None), self._at(t["path"])["name"]
            out.append({"kind": t["kind"], "ref": self.issue(*what), "name": name})
        return {"generation": 7, "refs": out}

    def _ref_check(self, p):
        for r in p["refs"]:
            if r["ref"] in self.refs:
                self.refs.move_to_end(r["ref"])
        return {"results": [{"valid": r["ref"] in self.refs} for r in p["refs"]]}

    def _device_parameters(self, p):
        """Pages, references and the header as dom_devices.device_parameters gives them."""
        dev = self._at(p["path"])
        offset = p.get("offset", 0)
        limit = p.get("limit", len(dev["params"]) if p.get("offset") is None else PAGE)
        assert limit <= PAGE or p.get("limit") is None
        picked = p.get("ref_selectors")
        rows = []
        for q in dev["params"][offset : offset + limit]:
            wanted = picked is None or q["index"] in picked or q["name"].lower() in picked
            rows.append(copy.deepcopy(q))
            if wanted and not p.get("omit_refs"):
                rows[-1]["ref"] = self.issue("param", q)
        if not p.get("with_device"):
            return rows
        head = {"name": dev["name"], "class_name": dev["name"], "type": "audio_effect"}
        return {"device": head, "parameters": rows}

    def _load_device(self, p):
        self.top.append(self._device(p["path"][-1]))
        after = [d["name"] for d in self.top]
        return {"operation": f"op{len(after)}", "state": "ready", "devices_after": after}

    def _rack(self, _p):
        return {"chains": self.chain or []}

    def _set_rack(self, _p):
        self.chain = []
        return {"status": "complete"}

    def _move_device(self, _p):
        self.chain.append(self.top.pop(0))
        return {}

    def _sample_parameters(self, p):
        shown = [[f"{35 * v:.2f} dB" for v in r["values"]] for r in p["requests"]]
        return {"results": [{"displays": d} for d in shown]}

    def _set_device_parameters(self, p):
        out = []
        for w in p["writes"]:
            kind, q = self.refs[w["parameter"]]  # KeyError: evicted
            assert kind == "param"
            q["value"] = w["value"]
            q["display"] = f"{35 * w['value']:.2f} dB"
            self.writes.append(q["name"])
            out.append({"name": q["name"], "value": q["value"], "display": q["display"]})
        return {"results": out}


BIG = [row(f"P{i}", index=i) for i in range(1100)]


def build(live, plan):
    call = chain.checked(live.call)
    return chain.execute(live.call, plan, chain.verify_target(call, plan), sleep=lambda _s: None)


def test_a_utility_that_names_its_gain_output_builds_completely():
    live = GroupLive(library={"StereoGain": [row("Balance", "C"), row("Output", index=1)]})
    stage = {"device": "StereoGain", "params": {"Gain": "-3 dB"}}
    out = build(live, chain.make_plan(live.call, [stage], 0, {}, None))
    assert out.status == "complete", out.stages
    assert live.writes == ["Output"]
    assert (out.stages[0].params[0].name, out.stages[0].params[0].exact) == ("Output", True)


def test_wrapping_large_devices_keeps_the_group_references():
    live = GroupLive(devices=["Big"], library={"Big": BIG})
    out = build(live, chain.make_rack_plan(live.call, 0, (), []))
    assert out.status == "complete", out.stages


def test_a_large_device_stage_keeps_the_group_references_for_the_next_stage():
    live = GroupLive(library={"Big": BIG, "Small": [row("Level")]})
    stages = [
        {"device": "Big", "params": {"P3": "-3 dB", "P1090": {"raw": 0.5}}},
        {"device": "Small", "params": {"Level": "-6 dB"}},
    ]
    out = build(live, chain.make_plan(live.call, stages, 0, {}, None))
    assert out.status == "complete", out.stages
    assert sorted(live.writes) == ["Level", "P1090", "P3"]


def test_a_control_that_changes_before_its_reference_is_issued_is_not_written():
    live = GroupLive(library={"Big": BIG})
    issue = live._ref_issue

    def renamed(p):
        if p["targets"][0]["kind"] == "param":
            live.top[0]["params"][3]["name"] = "Other"
        return issue(p)

    live._ref_issue = renamed
    stage = {"device": "Big", "params": {"P3": "-3 dB"}}
    out = build(live, chain.make_plan(live.call, [stage], 0, {}, None))
    assert (out.status, out.stop_reason) == ("partial", "settings_unresolved")
    assert live.writes == []


# ---- paged parameter reads -------------------------------------------------------------------


def _offsets(live):
    seen = []
    read = live._device_parameters
    live._device_parameters = lambda p: seen.append(p["offset"]) or read(p)
    return seen


@pytest.mark.parametrize(
    ("count", "offsets"),
    [(0, [0]), (5, [0]), (128, [0, 127]), (129, [0, 127]), (300, [0, 127, 254])],
)
def test_parameters_are_read_in_overlapping_pages(count, offsets):
    live = GroupLive(devices=["Big"], library={"Big": BIG[:count]})
    seen = _offsets(live)
    head, rows = chain.read_parameters(live.call, {"track": 0, "path": [0]}, expect=count)
    assert head["class_name"] == "Big" and [r["index"] for r in rows] == list(range(count))
    assert seen == offsets and not live.refs


def test_a_read_with_references_issues_at_most_one_page_of_them():
    live = GroupLive(devices=["Big"], library={"Big": BIG})
    _head, rows = chain.read_parameters(live.call, {"track": 0, "path": [0]}, {})
    assert len(rows) == 1100 and len(live.refs) == PAGE
    assert ["ref" in r for r in rows] == [True] * PAGE + [False] * (1100 - PAGE)
    live.refs.clear()
    picked = {"ref_selectors": [3, "p1090"]}
    _head, rows = chain.read_parameters(live.call, {"track": 0, "path": [0]}, picked)
    assert [r["index"] for r in rows if "ref" in r] == [3, 1090] and len(live.refs) == 2


def _shift_after_first_page(live, change):
    read = live._device_parameters

    def moved(p):
        if p.get("offset") and change:
            change.pop()(live.top[0])
            for i, q in enumerate(live.top[0]["params"]):
                q["index"] = i
        return read(p)

    live._device_parameters = moved


@pytest.mark.parametrize(
    "change",
    [
        lambda dev: dev["params"].pop(5),
        lambda dev: dev["params"].insert(5, row("New")),
        lambda dev: dev.update(name="Other"),
        lambda dev: dev.update(params=dev["params"][:100]),
    ],
    ids=["removed", "inserted", "replaced", "shrunk"],
)
def test_a_device_that_changes_between_pages_is_refused(change):
    live = GroupLive(devices=["Big"], library={"Big": BIG})
    _shift_after_first_page(live, [change])
    with pytest.raises(ChainError, match="changed while they were read"):
        chain.read_parameters(live.call, {"track": 0, "path": [0]})


def test_a_parameter_count_that_differs_from_the_listing_is_refused():
    live = GroupLive(devices=["Big"], library={"Big": BIG})
    with pytest.raises(ChainError, match="changed since it was listed"):
        chain.read_parameters(live.call, {"track": 0, "path": [0]}, expect=1099)


@pytest.mark.parametrize("count", [255, 256, 257])
def test_parameter_budget_at_last_partial_page(monkeypatch, count):
    monkeypatch.setattr(chain, "MAX_PARAMETERS", 256)
    live = GroupLive(devices=["Big"], library={"Big": BIG[:count]})
    _, rows, more = chain.all_pages(live.call, {"track": 0, "path": [0]})
    assert len(rows) == min(count, 256)
    assert more == (count > 256)


def test_a_device_past_the_parameter_budget_is_not_read(monkeypatch):
    monkeypatch.setattr(chain, "MAX_PARAMETERS", 256)
    live = GroupLive(devices=["Big"], library={"Big": BIG})
    seen = _offsets(live)
    with pytest.raises(ChainError, match="more than 256 parameters"):
        chain.read_parameters(live.call, {"track": 0, "path": [0]})
    assert seen == [0, 127, 254]


def test_a_stage_whose_device_shifts_between_pages_writes_nothing():
    live = GroupLive(library={"Big": BIG})
    _shift_after_first_page(live, [lambda dev: dev["params"].pop(5)])
    stage = {"device": "Big", "params": {"P3": "-3 dB"}}
    out = build(live, chain.make_plan(live.call, [stage], 0, {}, None))
    assert (out.status, out.stop_reason) == ("partial", "target_changed")
    assert live.writes == []
