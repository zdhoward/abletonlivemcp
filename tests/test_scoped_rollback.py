"""Scoped rollback of tool-created MIDI arrangement clips: only the receipt's own, unmodified
clips are deleted, after a human confirms them; never through Song.undo."""

import asyncio
import sys
import types
from pathlib import Path

import mcp_types
import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer

from abletonlivemcp import server
from abletonlivemcp.chain import checked
from abletonlivemcp.tools import arrangement

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "remote_script"))

from AbletonLiveMCP import handlers  # noqa: E402
from AbletonLiveMCP.safety import Safety  # noqa: E402
from test_batch3_dom import (  # noqa: E402, F401 - live_module is a fixture
    Clip,
    Note,
    Song,
    Track,
    live_module,
    refs,
)

PREVIEW, REVERT = "preview_created_arrangement_clips", "delete_created_arrangement_clips"


class Env:
    def __init__(self, permissions=("edit", "delete")):
        self.song = Song()
        self.song.undo = lambda: pytest.fail("a scoped revert must never use global undo")
        self.song.tracks.append(Track("Bass"))
        self.keys, self.bass = self.song.tracks[0], self.song.tracks[2]
        self.originals = [Clip(4.0, start=100.0), Clip(4.0, start=200.0)]
        self.originals[0].notes = [Note(1, 40, 0.0, 1.0)]
        self.keys.arrangement_clips.append(self.originals[0])
        self.bass.arrangement_clips.append(self.originals[1])
        self.safety = Safety(
            lambda: self.song, policy=lambda: False, permissions=lambda: set(permissions)
        )
        self.dispatch = handlers.make_dispatch(
            lambda: self.song, types.SimpleNamespace(), self.safety
        )

    def create(self, count=12, reversible=True):
        """``count`` clips, alternating between two tracks."""
        rows = refs(self.dispatch, {"kind": "track", "track": 0}, {"kind": "track", "track": 2})
        targets = [
            {
                "ref": rows[i % 2]["ref"],
                "start": i * 4.0,
                "length": 4.0,
                "name": f"New {i}",
                "notes": [{"pitch": 60, "start_time": 0.0, "duration": 1.0}],
            }
            for i in range(count)
        ]
        return self.dispatch(
            "create_arrangement_clips", {"targets": targets, "reversible": reversible}
        )

    def revert(self, receipt, **params):
        params = {"receipt": receipt, "generation": self.safety.generation, **params}
        return self.dispatch(REVERT, params)

    def clips(self):
        return [*self.keys.arrangement_clips, *self.bass.arrangement_clips]


@pytest.fixture
def live():
    return Env()


def test_removes_12_additions_and_keeps_originals_and_human_edits(live):
    out = live.create()
    assert out["status"] == "complete" and out["rollback"]["clips"] == 12
    receipt = out["rollback"]["receipt"]
    # afterwards a person adds a clip and edits an original one
    live.originals[0].name = "Human name"
    live.originals[0].notes.append(Note(2, 43, 1.0, 1.0))
    live.keys.create_midi_clip(300.0, 4.0)
    human = live.keys.arrangement_clips[-1]
    seen = live.dispatch(PREVIEW, {"receipt": receipt})
    assert seen["revertible"] and len(seen["clips"]) == 12 and len(live.clips()) == 15
    done = live.revert(receipt)
    assert done["status"] == "complete" and len(done["applied"]) == 12
    left = live.clips()
    assert len(left) == 3
    assert all(any(c is k for c in left) for k in [*live.originals, human])
    assert live.originals[0].name == "Human name" and len(live.originals[0].notes) == 2
    assert live.revert(receipt)["code"] == "unknown_receipt"  # single use


def _replace(env, clip):
    env.keys.delete_clip(clip)
    env.keys.create_midi_clip(clip.start_time, clip.length)
    twin = env.keys.arrangement_clips[-1]
    twin.name, twin.notes = clip.name, clip.notes


CHANGES = {
    "replaced": _replace,
    "deleted": lambda e, c: e.keys.delete_clip(c),
    "velocity": lambda e, c: setattr(c.notes[0], "velocity", 12.0),
    "probability": lambda e, c: setattr(c.notes[0], "probability", 0.5),
    "note past the end": lambda e, c: c.notes.append(Note(9, 61, 50.0, 1.0)),
    "notes cleared": lambda e, c: c.notes.clear(),
    "renamed": lambda e, c: setattr(c, "name", "Mine now"),
    "muted": lambda e, c: setattr(c, "muted", True),
    "resized": lambda e, c: setattr(c, "end_time", c.end_time - 1),
    "envelope": lambda e, c: c.create_automation_envelope(object()),
}


@pytest.mark.parametrize("change", CHANGES)
def test_one_changed_owned_clip_refuses_the_whole_revert(live, change):
    receipt = live.create()["rollback"]["receipt"]
    clip = next(c for c in live.keys.arrangement_clips if c.name == "New 4")
    CHANGES[change](live, clip)
    before = live.clips()
    seen = live.dispatch(PREVIEW, {"receipt": receipt})
    assert not seen["revertible"]
    assert [r["index"] for r in seen["clips"] if r["state"] != "unchanged"] == [4]
    out = live.revert(receipt)
    assert out["code"] == "target_changed" and "4" in out["message"]
    assert live.clips() == before


def test_stale_generation_and_unknown_receipts_refuse(live):
    receipt = live.create()["rollback"]["receipt"]
    old = live.safety.generation
    assert live.revert(receipt, generation=None)["code"] == "stale_generation"
    live.safety.invalidate()
    assert live.revert(receipt, generation=old)["code"] == "stale_generation"
    assert live.revert(receipt)["code"] == "stale_generation"  # new generation, old receipt
    assert live.dispatch(PREVIEW, {"receipt": receipt})["code"] == "stale_generation"
    assert live.revert("nope")["code"] == "unknown_receipt"
    assert len(live.clips()) == 14


def test_the_bridge_needs_the_delete_permission():
    env = Env(("edit",))
    receipt = env.create()["rollback"]["receipt"]
    assert env.revert(receipt)["code"] == "permission_denied"
    assert len(env.clips()) == 14


def test_receipts_are_opt_in_and_midi_only(live):
    assert "rollback" not in live.create(2, reversible=False)
    (track,) = refs(live.dispatch, {"kind": "track", "track": 1})
    target = {"ref": track["ref"], "start": 0, "kind": "audio", "file": "C:/a.wav"}
    with pytest.raises(ValueError, match="reversible"):
        live.dispatch("create_arrangement_clips", {"targets": [target], "reversible": True})


def test_reversible_creation_never_replaces_originals(live):
    row = refs(live.dispatch, {"kind": "track", "track": 0})[0]
    item = {"ref": row["ref"], "start": 100, "length": 4, "replace": True}
    with pytest.raises(ValueError, match="cannot replace"):
        live.dispatch("create_arrangement_clips", {"targets": [item], "reversible": True})
    assert live.clips() == live.originals


def test_partial_creation_owns_only_the_applied_clips(live, monkeypatch):
    native, made = live.bass.create_midi_clip, []

    def fails_second(start, length):
        if made:
            raise RuntimeError("native")
        made.append(start)
        native(start, length)

    monkeypatch.setattr(live.bass, "create_midi_clip", fails_second)
    out = live.create()
    assert out["status"] == "partial" and out["rollback"]["clips"] == 3
    assert live.revert(out["rollback"]["receipt"])["status"] == "complete"
    assert live.clips() == live.originals


def test_clip_created_before_note_error_can_be_reverted(live, monkeypatch):
    def broken(*args):
        raise RuntimeError("note failure")

    monkeypatch.setattr(Clip, "add_new_notes", broken)
    out = live.create(1)
    assert out["status"] == "partial" and out["rollback"]["clips"] == 1
    assert live.revert(out["rollback"]["receipt"])["status"] == "complete"
    assert live.clips() == live.originals


def test_an_unrecordable_receipt_keeps_the_applied_writes(live, monkeypatch):
    def broken(*_args):
        raise RuntimeError("unreadable")

    monkeypatch.setattr(Clip, "get_notes_extended", broken)
    out = live.create(2)
    assert out["status"] == "complete" and len(out["applied"]) == 2
    assert out["rollback"]["receipt"] is None


def test_a_partial_revert_keeps_the_receipt_for_the_clips_still_there(live, monkeypatch):
    receipt = live.create()["rollback"]["receipt"]
    native, calls = live.keys.delete_clip, []

    def fails_once(clip):
        calls.append(clip)
        if len(calls) == 2:
            raise RuntimeError("native")
        native(clip)

    monkeypatch.setattr(live.keys, "delete_clip", fails_once)
    out = live.revert(receipt)
    assert out["status"] == "partial" and out["remaining"] == 12 - len(out["applied"])
    assert live.revert(receipt)["status"] == "complete"
    assert live.clips() == live.originals


# ---- host: the human confirmation ---------------------------------------------------------------


def _host(env, monkeypatch, answer, during=None):
    """Create 12 clips and revert them through the real tools, over an in-process MCP client."""
    call = checked(env.dispatch)
    monkeypatch.setattr(server, "_writable", lambda *_args: None)
    monkeypatch.setattr(server, "_call", lambda m, p=None: call(m, p or {}))
    monkeypatch.setattr(arrangement, "_call", lambda m, p=None: call(m, p or {}))
    surface, asked = MCPServer("rollback-test"), []
    server.install(surface, frozenset(server.TOOLSETS))

    async def callback(_ctx, params):
        asked.append(params.message)
        if during:
            during()
        content = {"confirm": True} if answer == "accept" else None
        return mcp_types.ElicitResult(action=answer, content=content)

    async def go():
        note = {"pitch": 60, "start_time": 0.0, "duration": 1.0}
        clips = [{"track": 0, "start": i * 4.0, "notes": [note]} for i in range(12)]
        async with Client(surface, elicitation_callback=callback) as client:
            made = await client.call_tool(
                "live_create_arrangement_clips", {"clips": clips, "reversible": True}
            )
            assert not made.is_error, made
            receipt = made.structured_content["rollback"]["receipt"]
            return await client.call_tool("live_revert_arrangement_clips", {"receipt": receipt})

    return asyncio.run(go()), asked


def test_a_confirmed_revert_shows_every_clip_first(live, monkeypatch):
    result, asked = _host(live, monkeypatch, "accept")
    assert not result.is_error, result
    assert len(asked) == 1 and asked[0].count("\n- ") == 12, asked
    assert live.clips() == live.originals


def test_a_declined_revert_deletes_nothing(live, monkeypatch):
    _result, asked = _host(live, monkeypatch, "decline")
    assert len(asked) == 1 and len(live.clips()) == 14


def test_an_edit_while_the_form_is_open_refuses(live, monkeypatch):
    def edit():
        next(c for c in live.keys.arrangement_clips if c.start_time == 8.0).notes.clear()

    result, _asked = _host(live, monkeypatch, "accept", edit)
    assert result.is_error and "target_changed" in str(result.content)
    assert len(live.clips()) == 14
