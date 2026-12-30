"""One local authorization boundary scenario, including the independent Live gate."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from abletonlivemcp import permissions, server
from abletonlivemcp.tools import files

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "remote_script"))
from AbletonLiveMCP import safety  # noqa: E402


def test_local_permissions_and_file_roots_fail_closed(monkeypatch, tmp_path, caplog):
    assert permissions.allowed_permissions({}) == safety.PERMISSIONS
    for value in (None, "edit", ["edit", "unknown"], [1], []):
        config = {"read_only": False, "permissions": value}
        monkeypatch.setattr(server, "load_config", lambda config=config: config)
        monkeypatch.setattr(safety, "_read_config", lambda config=config: config)
        assert not permissions.allowed_permissions(config)
        assert not safety.config_permissions()
        with pytest.raises(server.ToolFailure, match="permission_denied"):
            server._writable("live_set_tracks")
    config = {"read_only": False, "permissions": ["transport"]}
    monkeypatch.setattr(server, "load_config", lambda: config)
    server._writable("live_transport")
    gate = safety.Safety(lambda: object(), policy=lambda: False, permissions=lambda: {"transport"})
    with pytest.raises(safety.Refused) as denied:
        gate.authorize("delete_tracks", {})
    assert denied.value.code == "permission_denied"
    with pytest.raises(safety.Refused) as denied:
        gate.authorize("set_session", {})
    assert denied.value.code == "permission_denied"
    assert "permission_denied" in caplog.text
    monkeypatch.delenv("ABLETONLIVEMCP_FILE_ROOTS", raising=False)
    with pytest.raises(ValueError, match="explicit"):
        files.confined(str(tmp_path / "export.mid"))
    monkeypatch.setenv("ABLETONLIVEMCP_FILE_ROOTS", str(tmp_path))
    assert files.confined(str(tmp_path / "export.mid")) == tmp_path / "export.mid"
    for suffix in (".mid", ".wav", ".vital"):
        with pytest.raises(ValueError, match="drive letter"):
            files.confined(str(tmp_path / ("export:other" + suffix)), (suffix,))
    with pytest.raises(ValueError, match="outside"):
        files.confined(str(tmp_path.parent / "outside.mid"))


def test_deleting_cues_or_replacing_needs_delete_on_host_and_bridge(monkeypatch):
    rename, drop = {"cues": [{"cue": 0, "action": "rename"}]}, {"cues": [{"action": "delete"}]}
    assert permissions.required_permissions("live_set_cue_points", rename) == {"edit"}
    assert permissions.required_permissions("live_set_cue_points", drop) == {"edit", "delete"}
    replace = {"if_exists": "replace"}
    assert "delete" in permissions.required_permissions("live_create_clips", replace)
    config = {"read_only": False, "permissions": ["edit"]}
    monkeypatch.setattr(server, "load_config", lambda: config)
    server._writable("live_set_cue_points", rename)
    with pytest.raises(server.ToolFailure, match="permission_denied"):
        server._writable("live_set_cue_points", drop)
    gate = safety.Safety(lambda: object(), policy=lambda: False, permissions=lambda: {"edit"})
    gate.check_policy("set_cue_points", {"cues": [{"cue": "R0", "action": "rename"}]})
    for method, params in (
        ("set_cue_points", {"cues": [{"cue": "R0", "action": "delete"}]}),
        ("create_clips", {"targets": [{"ref": "R0", "replace": True}]}),
        ("create_arrangement_clips", {"targets": [{"ref": "R0", "replace": True}]}),
    ):
        with pytest.raises(safety.Refused) as denied:
            gate.authorize(method, params)
        assert denied.value.code == "permission_denied", method


def test_a_revert_needs_delete_only_when_its_receipt_created_clips(monkeypatch):
    tool, need = "live_revert_arrangement_clips", permissions.required_permissions
    assert need(tool, {}, "restores") == {"edit"}
    assert need(tool, {}, "deletes") == {"edit", "delete"}
    assert need(tool, {}) == {"edit", "delete"}  # kind not read yet: fail closed
    assert need(tool, {}, permissions.BEFORE_PLAN) == {"edit"}
    assert need("live_delete", {}, "restores") == {"delete"}  # only a revert follows the kind
    drop = {"cues": [{"action": "delete"}]}
    assert need("live_set_cue_points", drop, "restores") == {"edit", "delete"}
    config = {"read_only": False, "permissions": ["edit"]}
    monkeypatch.setattr(server, "load_config", lambda: config)
    server._writable(tool, {}, "restores")
    for action in ("deletes", None, "anything else"):
        with pytest.raises(server.ToolFailure, match="permission_denied.*delete"):
            server._writable(tool, {}, action)
    gate = safety.Safety(lambda: object(), policy=lambda: False, permissions=lambda: {"edit"})
    gate.check_policy("restore_edited_arrangement_clips", {})  # the bridge agrees: edit only
    with pytest.raises(safety.Refused):
        gate.authorize("delete_created_arrangement_clips", {})


def test_allowed_writes_are_audited_without_arguments(monkeypatch, caplog):
    config = {"read_only": False, "permissions": ["transport", "edit"]}
    monkeypatch.setattr(server, "load_config", lambda: config)
    with caplog.at_level("INFO", logger="abletonlivemcp.audit"):
        server._writable("live_set_tracks")
    records = [r.getMessage() for r in caplog.records if r.name == "abletonlivemcp.audit"]
    assert records == ["allowed tool=live_set_tracks permissions=edit"]


def test_audit_env_attaches_one_stderr_handler(monkeypatch):
    monkeypatch.setattr(server._audit, "handlers", [])
    monkeypatch.setattr(server._audit, "level", server._audit.level)
    monkeypatch.delenv(server.AUDIT_ENV, raising=False)
    server.enable_audit_log()
    assert server._audit.handlers == []
    monkeypatch.setenv(server.AUDIT_ENV, "1")
    server.enable_audit_log()
    server.enable_audit_log()
    assert len(server._audit.handlers) == 1


def test_read_only_discovery_filters_writes_without_changing_tool_registry():
    code = (
        "import asyncio; from abletonlivemcp import server; "
        "tools=asyncio.run(server.mcp.list_tools()); "
        "assert tools and all(t.annotations.read_only_hint for t in tools); "
        "assert 'live_delete' in server.SPECS; print(len(tools))"
    )
    env = {**os.environ, "ABLETONLIVEMCP_READ_ONLY_TOOLS": "1", "ABLETONLIVEMCP_TOOLSETS": "all"}
    result = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    assert int(result.stdout.strip()) > 0
