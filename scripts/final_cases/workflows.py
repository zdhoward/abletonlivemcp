"""Hooks for the mix-plan and group scenarios.

Live gives scripts no way to make the first group, so the scenarios that create one are opt-in:
the runner's ``--seed-group NAME`` names an empty seed group made by hand in a disposable Set."""

from __future__ import annotations


def _names(reply) -> list[tuple]:
    return [(row["track"], row["name"]) for row in reply["tracks"]]


async def check_same_tracks(run, case, chk):
    """The track list equals the one saved as ``group_before``."""
    before = run.saved["group_before"]
    now = await run.h.tool("live_get_tracks")
    chk.require(
        now["track_count"] == before["track_count"] and _names(now) == _names(before),
        "the track list is as it was before",
        f"{before['track_count']} -> {now['track_count']} tracks",
    )


async def find_seed(run, case, chk):
    """Exactly one group has the name given on the command line; the tool checks the rest."""
    wanted = run.saved["seed_group"]
    found = [
        row
        for row in run.saved["group_before"]["tracks"]
        if row["name"] == wanted and row["kind"] == "group"
    ]
    chk.require(len(found) == 1, f"one group is named {wanted!r}", str(len(found)), fatal=True)
    run.saved["group_seed"] = found[0]
    for label in ("group", "group-midi", "group-audio"):
        run.own(label, "track")


async def check_group(run, case, chk):
    """The receipt and a fresh read both match the dry run; every older track is still there."""
    plan, made = run.saved["group_plan"]["plan"], run.saved["group_made"]
    rows = {row["track"]: row for row in run.saved["group_after"]["tracks"]}
    group = plan["group"]["track"]
    chk.require(
        made["group"]["track"] == group
        and rows[group]["kind"] == "group"
        and rows[group]["name"] == plan["group"]["name"],
        "the group is where the dry run said",
        repr(made["group"]),
    )
    for member in plan["members"]:
        row = rows[member["track"]]
        chk.require(
            (row["name"], row["kind"], row["group"]) == (member["name"], member["kind"], group),
            f"member {member['name']} is in the group",
            repr(row),
        )
    spare = plan["placeholder"]["track"]
    chk.require(rows[spare]["group"] == group, "the placeholder is in the group")
    start, by = plan["shifted"]["from"], plan["shifted"]["by"]
    expected = {
        (t + by if isinstance(t, int) and t >= start else t, name)
        for t, name in _names(run.saved["group_before"])
    }
    kept = {(t, r["name"]) for t, r in rows.items() if t not in range(start, start + by)}
    chk.require(kept == expected, "older tracks only moved down as planned")
