"""Deleting what this server made and nobody changed needs no form; anything else still does."""

import asyncio

import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer

from abletonlivemcp import server
from abletonlivemcp.tools import tracks
from test_batch3_dom import env, live_module, ok, refs  # noqa: F401 - fixtures

SLOT = {"kind": "slot", "track": 0, "scene": 1}
CLIP = {"kind": "clip", "track": 0, "scene": 1, "created": True}


def make(dispatch):
    note = {"pitch": 60, "start_time": 0, "duration": 1}
    (slot,) = refs(dispatch, SLOT)
    target = {"ref": slot["ref"], "kind": "midi", "length": 4, "notes": [note]}
    ok(dispatch("create_clips", {"targets": [target]}))
    (row,) = refs(dispatch, CLIP)
    return row


def delete(dispatch, row):
    target = {"kind": "clip", "ref": row["ref"]}
    return dispatch("delete_clips", {"targets": [target], "only_created": True})


def test_a_clip_made_here_is_ours_until_someone_changes_it(env):  # noqa: F811
    song, dispatch = env
    row = make(dispatch)
    assert row["created"] is True
    song.tracks[0].clip_slots[1].clip.notes[0].velocity = 12.0  # a person, after the plan
    out = delete(dispatch, row)
    assert out["code"] == "target_changed" and song.tracks[0].clip_slots[1].has_clip
    (again,) = refs(dispatch, CLIP)
    assert again["created"] is False


def test_our_own_clip_is_deleted_and_a_persons_clip_is_not(env):  # noqa: F811
    song, dispatch = env
    row = make(dispatch)
    song.tracks[0].clip_slots[2].create_clip(4.0)
    (theirs,) = refs(dispatch, {**CLIP, "scene": 2})
    assert theirs["created"] is False
    assert delete(dispatch, theirs)["code"] == "target_changed"
    ok(delete(dispatch, row))
    assert [s.has_clip for s in song.tracks[0].clip_slots] == [False, False, True]


@pytest.mark.parametrize("created", [True, False])
def test_a_client_without_forms_deletes_only_our_own(monkeypatch, created):
    sent = []

    def bridge(method, params=None):
        if method == "ref_issue":
            assert params["targets"][0]["created"] is True
            row = {"kind": "track", "ref": "r", "name": "A", "created": created}
            return {"generation": 1, "refs": [row]}
        sent.append((method, params["only_created"]))
        return {"status": "complete", "applied": []}

    monkeypatch.setattr(server, "_writable", lambda *_args: None)
    monkeypatch.setattr(server, "_call", bridge)
    monkeypatch.setattr(tracks, "_call", bridge)
    surface = MCPServer("own")
    surface.add_tool(server.tool("live_delete"), name="live_delete", annotations=server.DESTRUCTIVE)

    async def go():
        async with Client(surface) as client:  # no elicitation callback: no form
            target = {"kind": "track", "track": 2, "expect_name": "A"}
            return await client.call_tool("live_delete", {"targets": [target]})

    result = asyncio.run(go())
    assert bool(result.is_error) is not created, result
    assert sent == ([("delete_tracks", True)] if created else [])
    if not created:
        assert "created itself and nobody changed" in result.content[0].text
