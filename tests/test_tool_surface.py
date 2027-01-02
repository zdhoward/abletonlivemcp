"""The MCP tool surface: per-module snapshots, count and byte budgets, toolsets, selectors.

A surface change is deliberate. Regenerate only your own modules' snapshots with
``ABLETONLIVEMCP_UPDATE_SURFACE=clips,notes pytest tests/test_tool_surface.py`` (other modules'
files are never touched), or every snapshot at once with ``ABLETONLIVEMCP_UPDATE_SURFACE=all``
(the integrator's single global refresh after merges; it also deletes snapshots of modules that
no longer register tools). Review the diff either way.
"""

import asyncio
import inspect
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer
from pydantic import TypeAdapter, ValidationError

from abletonlivemcp import server
from abletonlivemcp.models import ClipAddr, DevicePath, ParamSel, TrackSel
from abletonlivemcp.output_models import TOOL_OUTPUTS

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import proof_contract  # noqa: E402 - development metadata, not shipped in the package

SNAPSHOTS = Path(__file__).parent / "tool_surface"
PRESETS = [server.READ, server.CREATE, server.OVERWRITE, server.CONTROL, server.DESTRUCTIVE]
UPDATE_ENV = "ABLETONLIVEMCP_UPDATE_SURFACE"


def _listing(enabled) -> list[dict]:
    surface = MCPServer("surface")
    server.install(surface, frozenset(enabled))
    tools = asyncio.run(surface.list_tools())
    return [t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in tools]


def _update_snapshots(by_module: dict[str, list], request: str) -> None:
    """``all``/``1``: rewrite every snapshot and delete stale ones. A comma list: rewrite (or, with
    no tools left, delete) only the named modules' files. Empty: write nothing."""
    names = {n.strip() for n in request.split(",") if n.strip()}
    if not names:
        return
    SNAPSHOTS.mkdir(exist_ok=True)
    if names & {"all", "1"}:
        for old in SNAPSHOTS.glob("*.json"):
            if old.stem not in by_module:
                old.unlink()
        names = set(by_module)
    for module in sorted(names):
        path = SNAPSHOTS / f"{module}.json"
        tools = by_module.get(module)
        if not tools:
            path.unlink(missing_ok=True)
            continue
        text = json.dumps(sorted(tools, key=lambda t: t["name"]), indent=1, sort_keys=True)
        path.write_text(text + "\n", encoding="utf-8")


def test_tool_surface_snapshots_per_module():
    by_module: dict[str, list] = {}
    for tool in _listing(server.TOOLSETS):
        spec = server.SPECS[tool["name"]]
        assert tool["title"] and spec.annotations in PRESETS, tool["name"]
        assert "outputSchema" in tool, tool["name"]
        by_module.setdefault(spec.module.rsplit(".", 1)[-1], []).append(tool)
    _update_snapshots(by_module, os.environ.get(UPDATE_ENV, ""))
    stored = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in SNAPSHOTS.glob("*.json")}
    assert sorted(stored) == sorted(by_module), "a module gained or lost its tools"

    def canonical(tools):
        # Python 3.13 strips docstring indentation at compile time; earlier versions do not.
        # Compare the same prose while keeping schemas, annotations and byte-budget checks exact.
        return [{**t, "description": inspect.cleandoc(t["description"])} for t in tools]

    for module, tools in by_module.items():
        assert canonical(stored[module]) == canonical(sorted(tools, key=lambda t: t["name"])), (
            f"{module} surface changed"
        )


def _utf8_size(listing) -> int:
    text = json.dumps(listing, separators=(",", ":"), ensure_ascii=False)
    return len(text.encode("utf-8"))


def test_core_listing_fits_the_utf8_byte_budget():
    listing = _listing({"core"})
    size = _utf8_size(listing)
    limit = proof_contract.CORE_LISTING_BYTES
    assert size <= limit, f"core list_tools is {size} UTF-8 bytes (limit {limit})"
    inputs = sum(_utf8_size(t["inputSchema"]) for t in listing)
    assert inputs <= proof_contract.CORE_INPUT_BYTES


def test_default_listing_fits_the_utf8_byte_budget():
    listing = _listing(server.DEFAULT_TOOLSETS)
    size = _utf8_size(listing)
    limit = proof_contract.DEFAULT_LISTING_BYTES
    assert size <= limit, f"default list_tools is {size} UTF-8 bytes (limit {limit})"
    inputs = sum(_utf8_size(t["inputSchema"]) for t in listing)
    assert inputs <= proof_contract.DEFAULT_INPUT_BYTES, inputs


def test_optional_inputs_drop_only_the_redundant_null_branch():
    for tool in _listing(server.TOOLSETS):
        text = json.dumps(tool["inputSchema"])
        assert '"default": null' not in text, tool["name"]
    schema = {
        "properties": {
            "a": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
            "b": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
            "c": {"anyOf": [{"type": "integer"}, {"type": "null"}], "default": 3},
            "d": {"anyOf": [{"type": "integer"}, {"type": "string"}, {"type": "null"}]},
        },
        "required": ["b"],
    }
    server._drop_optional_null(schema)
    props = schema["properties"]
    assert props["a"] == {"type": "integer"}
    assert props["b"]["anyOf"][-1] == {"type": "null"}  # required: null stays explicit
    assert props["c"]["anyOf"][-1] == {"type": "null"}  # non-null default: null stays
    assert props["d"] == {"anyOf": [{"type": "integer"}, {"type": "string"}]}


def test_output_contracts_cover_tools_and_preserve_unknown_receipt_data():
    assert set(TOOL_OUTPUTS) == set(server.SPECS)
    assert all(t["outputSchema"].get("properties") for t in _listing(server.TOOLSETS))
    receipt = {
        "status": "partial", "items": [
            {"index": 0, "outcome": "unknown", "error": "lost response", "future": 1}
        ], "stopped_at": 0, "error": "read state before retry", "applied": [],
        "future": {"preserve": True},
    }
    adapter = TypeAdapter(TOOL_OUTPUTS["live_create_clips"])
    assert adapter.dump_python(adapter.validate_python(receipt), mode="json") == receipt
    with pytest.raises(ValidationError):
        adapter.validate_python({**receipt, "status": "success"})


def test_only_section_analysis_always_requires_a_snapshot():
    data = {"source": {}, "metrics": {}, "mode": "max_metrics"}
    reply = {"provenance": "live_object_text_untrusted", "data": data}
    assert TypeAdapter(TOOL_OUTPUTS["live_analyze_audio"]).validate_python(reply) == reply
    section = TypeAdapter(TOOL_OUTPUTS["live_analyze_section"])
    with pytest.raises(ValidationError, match="snapshot"):
        section.validate_python(reply)
    data.pop("mode")
    data["snapshot"] = "reference"
    assert section.validate_python(reply) == reply


def test_tool_counts_stay_within_the_caps():
    core = [s for s in server.SPECS.values() if s.toolset == "core"]
    assert len(core) <= proof_contract.CORE_LIMIT, sorted(s.name for s in core)
    assert len(server.SPECS) <= proof_contract.ALL_LIMIT
    final = proof_contract.final_tools()
    assert sum(1 for m in final.values() if server.toolset_of(m) == "core") == 32
    assert len(final) == 70


def test_registered_tools_use_final_or_legacy_names_in_their_planned_module():
    final, legacy = proof_contract.final_tools(), proof_contract.legacy_tools()
    assert not set(final) & set(legacy)
    for name, spec in server.SPECS.items():
        module = spec.module.rsplit(".", 1)[-1]
        assert final.get(name, legacy.get(name)) == module, f"{name} is not planned in {module}"
    assert set(proof_contract.FINAL_SURFACE) == set(proof_contract.OWNER)
    assert {server.toolset_of(m) for m in proof_contract.FINAL_SURFACE} == set(server.TOOLSETS)


def test_toolset_switch_and_unknown_name_stops_startup():
    assert server.select_toolsets(None) == {"core", "automation", "arrangement"}
    assert server.select_toolsets("drums, Racks") == {
        "core", "automation", "arrangement", "drums", "racks"
    }
    assert server.select_toolsets(["all"]) == set(server.TOOLSETS) - {"experimental"}
    assert server.toolset_of("abletonlivemcp.tools.devices_advanced") == "devices-advanced"
    env = {**os.environ, server.TOOLSETS_ENV: "core,bogus"}
    run = subprocess.run(
        [sys.executable, "-m", "abletonlivemcp.server"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 2 and "bogus" in run.stderr


def test_track_selectors_describe_their_string_forms():
    seen = 0
    for tool in _listing(server.TOOLSETS):
        for name, prop in tool["inputSchema"]["properties"].items():
            sel = prop.get("items", prop) if name in ("tracks", "to_track", "track") else None
            if sel and "return:" in json.dumps(sel):
                assert sel["description"] == 'Track index, "return:N" or "master"', tool["name"]
                assert len(sel["anyOf"]) == 2, tool["name"]
                seen += 1
    assert seen >= 15  # plus nested models (ClipAddr, ...) in $defs


def test_selectors_and_lease_ride_on_every_call(monkeypatch):
    track, path, param = TypeAdapter(TrackSel), TypeAdapter(DevicePath), TypeAdapter(ParamSel)
    sels = [0, "return:1", "master"]
    assert [track.validate_python(v) for v in sels] == sels
    assert path.validate_python([0, "pad:36", 1]) == [0, "pad:36", 1]
    assert param.validate_python("Gain") == "Gain"
    assert ClipAddr(track="master", scene=2).scene == 2
    for bad, adapter in (("return:x", track), (-1, track), (["pad:36"], path), ([0] * 13, path)):
        with pytest.raises(ValidationError):
            adapter.validate_python(bad)
    assert server.shape([{"a": 1, "b": 2}], "concise", ("a",)) == [{"a": 1}]

    sent = []
    monkeypatch.setattr(server._bridge, "call", lambda m, p=None: sent.append((m, p)) or {})
    monkeypatch.setattr(server, "_lease", "TOKEN")
    server._call("set_track_name", {"track": "R"})
    server._call("tracks")
    assert [p["lease"] for _, p in sent] == ["TOKEN", "TOKEN"]
