"""Scoped rollback of one call's MIDI arrangement clips: only the receipt's own, unmodified
clips are deleted (created) or restored (edited), after a human confirms; never Song.undo."""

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
from abletonlivemcp.tools import arrangement, notes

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


# ---- edits of existing clips ---------------------------------------------------------------------

RESTORE = "restore_edited_arrangement_clips"


@pytest.fixture
def edited(live):
    """``live`` whose first original holds three notes with every extended field set."""
    clip = live.originals[0]
    clip.notes = [Note(i, 40 + i, float(i), 0.5, 90.0 + i) for i in (1, 2, 3)]
    for n in clip.notes:
        n.probability, n.velocity_deviation, n.release_velocity = 0.25, 7.0, 33.0
    clip._next_id = 4
    return live


def _ref(live, track=0):
    return refs(live.dispatch, {"kind": "arr_clip", "track": track, "arrangement": 0})[0]


def _edit_notes(live, **ops):
    target = {"kind": "arr_clip", "ref": _ref(live)["ref"]}
    return live.dispatch("edit_notes", {"targets": [target], "reversible": True, **ops})


def _edit_clips(live, *items, reversible=True):
    targets = [{"ref": _ref(live, track)["ref"], **fields} for track, fields in items]
    return live.dispatch("edit_arrangement_clips", {"targets": targets, "reversible": reversible})


def _restore(live, receipt, **params):
    params = {"receipt": receipt, "generation": live.safety.generation, **params}
    return live.dispatch(RESTORE, params)


def test_switching_between_same_named_grooves_invalidates_edit_receipt(edited):
    class Groove:
        name = "Swing"

    clip = edited.originals[0]
    clip.groove = first = Groove()
    receipt = _edit_clips(edited, (0, {"muted": True}))["rollback"]["receipt"]
    assert edited.dispatch(PREVIEW, {"receipt": receipt})["revertible"]
    clip.groove = Groove()
    assert clip.groove is not first and clip.has_groove
    assert _restore(edited, receipt)["code"] == "target_changed"
    assert clip.muted


def _sound(clip):
    """Every exposed note field except the id."""
    return sorted(tuple(v for k, v in vars(n).items() if k != "note_id") for n in clip.notes)


ADD = [{"pitch": 72, "start_time": 0.0, "duration": 1.0}]
NOTE_EDITS = {
    "add": ({"add": ADD}, 0),
    "modify": ({"modify": [{"note_id": 1, "pitch": 50, "velocity": 5.0, "mute": True}]}, 0),
    "transpose": ({"transpose": {"semitones": 12}}, 0),
    "remove": ({"remove_ids": [2]}, 1),
    "everything": (
        {
            "remove_ids": [1],
            "transpose": {"semitones": 1},
            "duplicate_region": {"start": 2.0, "length": 1.0, "dest": 9.0},
            "add": ADD,
        },
        1,
    ),
}


@pytest.mark.parametrize("edit", NOTE_EDITS)
def test_a_note_edit_is_restored_exactly_and_nothing_else_moves(edited, monkeypatch, edit):
    ops, recreated = NOTE_EDITS[edit]
    clip, other = edited.originals

    def add(self, specs):  # the shared fake drops the extended fields on add; Live keeps them
        for s in specs:
            self.notes.append(Note(self._next_id, 0, 0.0, 1.0))
            vars(self.notes[-1]).update(vars(s))
            self._next_id += 1
        return tuple(range(self._next_id - len(specs), self._next_id))

    monkeypatch.setattr(Clip, "add_new_notes", add)
    before = _sound(clip)
    out = _edit_notes(edited, **ops)
    assert out["status"] == "complete" and _sound(clip) != before
    assert out["rollback"]["clips"] == 1 and out["rollback"]["recreated_notes"] == recreated
    other.name = "Human name"  # a later edit elsewhere survives
    receipt = out["rollback"]["receipt"]
    seen = edited.dispatch(PREVIEW, {"receipt": receipt})
    assert seen["kind"] == "edited" and seen["revertible"]
    done = _restore(edited, receipt)
    assert done["status"] == "complete" and done["remaining"] == 0, done
    assert _sound(clip) == before and other.name == "Human name"
    assert edited.clips() == edited.originals
    assert _restore(edited, receipt)["code"] == "unknown_receipt"  # single use


def test_clip_field_edits_are_restored_once_per_clip(edited):
    a, b = edited.originals
    out = _edit_clips(
        edited,
        (0, {"name": "X", "color_index": 5, "signature": [3, 8]}),
        (0, {"name": "Y"}),  # the same clip again: the first snapshot counts
        (2, {"muted": True, "velocity_amount": 0.5}),
    )
    assert out["status"] == "complete" and out["rollback"]["clips"] == 2
    assert (a.name, b.muted) == ("Y", True)
    assert _restore(edited, out["rollback"]["receipt"])["status"] == "complete"
    assert (a.name, a.color_index) == ("clip", 0)
    assert (a.signature_numerator, a.signature_denominator) == (4, 4)
    assert (b.muted, b.velocity_amount) == (False, 0.0)


@pytest.mark.parametrize("change", CHANGES)
def test_an_edited_clip_changed_since_refuses_the_whole_restore(edited, change):
    made = _edit_clips(edited, (0, {"color_index": 5}), (2, {"color_index": 6}))["rollback"]
    clip, other = edited.originals
    CHANGES[change](edited, clip)
    out = _restore(edited, made["receipt"])
    assert out["code"] == "target_changed" and "clip 0" in out["message"]
    assert (clip.color_index, other.color_index) == (5, 6)


def test_an_edit_receipt_ends_with_its_set_and_fits_only_its_own_revert(edited):
    receipt = _edit_clips(edited, (0, {"name": "X"}))["rollback"]["receipt"]
    assert edited.revert(receipt)["code"] == "wrong_receipt"  # never a deletion
    created = edited.create(1)["rollback"]["receipt"]
    assert _restore(edited, created)["code"] == "wrong_receipt"
    assert _restore(edited, receipt, generation=None)["code"] == "stale_generation"
    edited.safety.invalidate()
    assert _restore(edited, receipt)["code"] == "stale_generation"
    assert edited.originals[0].name == "X" and len(edited.clips()) == 3


def test_edits_that_cannot_be_restored_refuse_before_writing(edited):
    for fields in ({"loop": [0, 2]}, {"markers": [0, 2]}, {"looping": False}):
        with pytest.raises(ValueError, match="cannot be reversible"):
            _edit_clips(edited, (0, {"name": "X", **fields}))
    edited.song.tracks[1].arrangement_clips.append(Clip(4.0, audio=True, start=0.0))
    with pytest.raises(ValueError, match="only supported for MIDI"):
        _edit_clips(edited, (0, {"name": "X"}), (1, {"name": "X"}))
    session = edited.keys.clip_slots[0].clip = Clip(4.0)
    (ref,) = refs(edited.dispatch, {"kind": "clip", "track": 0, "scene": 0})
    target = {"kind": "clip", "ref": ref["ref"]}
    with pytest.raises(ValueError, match="arrangement lane"):
        edited.dispatch("edit_notes", {"targets": [target], "add": ADD, "reversible": True})
    assert edited.originals[0].name == "clip" and not session.notes
    assert "rollback" not in _edit_clips(edited, (0, {"loop": [0, 2]}), reversible=False)


def test_unreadable_after_failed_restore_preserves_original_failure(edited, monkeypatch):
    from AbletonLiveMCP import arrangement_rollback

    receipt = _edit_notes(edited, transpose={"semitones": 1})["rollback"]["receipt"]

    def unreadable(*args):
        raise LookupError("snapshot failed")

    def fail(*args):
        monkeypatch.setattr(arrangement_rollback, "_content", unreadable)
        raise RuntimeError("original failure")

    monkeypatch.setattr(Clip, "apply_note_modifications", fail)
    out = _restore(edited, receipt)
    assert out["error"] == "RuntimeError: write_failed"
    preview = edited.dispatch(PREVIEW, {"receipt": receipt})
    assert not preview["revertible"] and preview["clips"][0]["state"] == "unreadable"


def test_a_failed_restore_keeps_a_receipt_that_can_be_tried_again(edited, monkeypatch):
    clip, before = edited.originals[0], _sound(edited.originals[0])
    receipt = _edit_notes(edited, transpose={"semitones": 1}, add=ADD)["rollback"]["receipt"]
    native, calls = Clip.apply_note_modifications, []

    def fails_once(self, raw):
        calls.append(raw)
        if len(calls) == 1:
            raise RuntimeError("native")
        native(self, raw)

    monkeypatch.setattr(Clip, "apply_note_modifications", fails_once)
    out = _restore(edited, receipt)
    assert out["status"] == "partial" and out["remaining"] == 1
    assert _restore(edited, receipt)["status"] == "complete" and _sound(clip) == before


def test_the_tools_restore_edits_after_a_confirmation_each(edited, monkeypatch):
    call = checked(edited.dispatch)
    monkeypatch.setattr(server, "_writable", lambda *_args: None)
    for module in (server, arrangement, notes):
        monkeypatch.setattr(module, "_call", lambda m, p=None: call(m, p or {}))
    surface, asked = MCPServer("restore-test"), []
    server.install(surface, frozenset(server.TOOLSETS))
    clip, before = edited.originals[0], _sound(edited.originals[0])

    async def callback(_ctx, params):
        asked.append(params.message)
        return mcp_types.ElicitResult(action="accept", content={"confirm": True})

    async def go():
        address = {"track": 0, "arrangement": 0}
        edits = (
            ("live_edit_notes", {"clip": address, "transpose": {"semitones": 2}}),
            ("live_edit_arrangement_clips", {"targets": [{"clip": address, "name": "X"}]}),
        )
        async with Client(surface, elicitation_callback=callback) as client:
            receipts = []
            for tool, args in edits:
                made = await client.call_tool(tool, {**args, "reversible": True})
                assert not made.is_error, made
                receipts.append(made.structured_content["rollback"]["receipt"])
            for receipt in reversed(receipts):  # newest first
                args = {"receipt": receipt}
                done = await client.call_tool("live_revert_arrangement_clips", args)
                assert not done.is_error, done

    asyncio.run(go())
    assert len(asked) == 2 and "name='clip'" in asked[0] and "3 after the restore" in asked[1]
    assert all(
        "restores exactly" in message and "deletes exactly" not in message for message in asked
    )
    assert clip.name == "clip" and _sound(clip) == before
