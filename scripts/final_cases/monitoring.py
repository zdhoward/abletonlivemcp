"""Hooks for the monitoring, meter, scoped-revert and rack-placement scenarios.

``live_analyze_audio`` is always given ``file``: without it the tool would capture an input."""

from __future__ import annotations

import math
import struct
import tempfile
import wave
from pathlib import Path

from live_harness import Abort

RATE = 48000


def _write_tone(path: Path) -> None:
    """Two seconds of a stereo 1 kHz sine: peak 0.5, then the same tone at half the level."""
    frames = bytearray()
    for n in range(2 * RATE):
        level = 0.5 if n < RATE else 0.25
        value = round(level * 32767 * math.sin(2 * math.pi * 1000 * n / RATE))
        frames += struct.pack("<hh", value, value)
    with wave.open(str(path), "wb") as out:
        out.setnchannels(2)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes(bytes(frames))


async def check_audio_file(run, case, chk):
    """Known levels from a generated file, which is deleted again before this returns."""

    def near(label, got, want, tol=0.1):
        ok = isinstance(got, int | float) and abs(got - want) <= tol
        chk.require(ok, f"{label} ~= {want}", repr(got))

    with tempfile.TemporaryDirectory(prefix="almcp-final-", dir=run.saved["scratch_dir"]) as tmp:
        path = Path(tmp) / "tone.wav"
        _write_tone(path)
        args = {"seconds": 1, "file": str(path)}
        loud = await run.h.tool("live_analyze_audio", args)
        chk.require("input" not in loud["source"], "the source is the file, not an input")
        near("sample peak dBFS", loud["metrics"]["sample_peak_dbfs"], -6.02)
        near("RMS dBFS", loud["metrics"]["rms_dbfs"], -9.03)
        near("correlation", loud["metrics"]["correlation"], 1.0, 0.001)
        quiet = await run.h.tool(
            "live_analyze_audio", {**args, "start_seconds": 1, "reference": loud["snapshot"]}
        )
        compared = quiet["comparison"]
        near("match gain dB", compared["match_gain_db"], 6.02)
        near("matched 500-2000 Hz delta dB", compared["matched_band_delta_db"]["500-2000"], 0.0)
        ok, detail = await run.h.expect_refusal(
            "invalid_request", "live_analyze_audio", {**args, "start_seconds": 1.5}
        )
        chk.require(ok, "a window past the end of the file refuses", detail)


async def check_meter(run, case, chk):
    """The range started by the last step: complete, sampled inside it, everything put back."""
    record = await run.settle(run.saved["meter"]["operation"])
    if record["state"] == "unknown":
        raise Abort(f"{case['id']}: meter operation unknown ({record.get('reason')})")
    result = record.get("result") or {}
    done = record["state"] == "ready" and result.get("status") == "complete"
    chk.require(done, "meter range completed", repr(result.get("rejected")), fatal=True)
    data = result["measurement"]
    chk.require(
        data["is_db"] is False and data["sample_count"] >= 5,
        "enough samples, not dB", str(data["sample_count"]),
    )  # fmt: skip
    chk.require(
        0 <= data["first_beat"] <= data["last_beat"] < 4,
        "every sample is in the range", f"{data['first_beat']}..{data['last_beat']}",
    )  # fmt: skip
    tracks = [row["track"] for row in data["tracks"]]
    chk.require(
        tracks == run.saved["meter"]["tracks"] and tracks[-1] == "master",
        "the requested track and Main were sampled", repr(tracks),
    )  # fmt: skip
    levels = [v for row in data["tracks"] for v in (row["peak"], *row["left"], *row["right"])]
    chk.require(all(0 <= v <= 1 for v in levels), "levels are normalized 0..1")
    back = result["restored"]
    restored = back["transport"] == back["playhead"]["state"] == "restored"
    chk.require(
        restored and back["loop"] in ("unchanged", "restored"),
        "transport, playhead and loop are back", repr(back),
    )  # fmt: skip


async def check_reverted(run, case, chk):
    """Only the receipt's clips are gone; the earlier clip and the edited one are still there."""
    track = run.saved["fx"]["applied"][0]["track"]
    got = await run.h.tool("live_get_arrangement", {"tracks": [track], "include": ["clips"]})
    names = sorted(clip["name"] for clip in got["tracks"][0]["clips"])
    kept = ["ALMCP-FINAL arr", "ALMCP-FINAL edited"]
    chk.require(names == kept, "only the receipt's clips were deleted", repr(names))


async def _devices(run, track, path):
    args = {"track": track, "path": path} if path else {"track": track}
    listed = await run.h.tool("live_get_device_parameters", args)
    return [d["class_name"] for d in listed["devices"]]


async def check_chain_placement(run, case, chk):
    """A load aimed at a nested rack chain either lands there, or is reported exactly where it
    landed instead. Live decides which; a misplacement reported as success fails."""
    if "chain_load" not in run.saved:  # the step was a supported refusal: nothing was loaded
        return
    track, target = run.saved["dev_drums"]["applied"][0]["track"], [0, "pad:36", 0, 0]
    parents = {"placement_track": [], "placement_pad": [0, "pad:36"]}
    before = {
        key: [d["class_name"] for d in run.saved[key]["devices"]]
        for key in ("placement_target", *parents)
    }
    record = await run.settle(run.saved["chain_load"])
    result = record.get("result") or {}
    if record["state"] == "ready":
        inside = await _devices(run, track, target)
        chk.require(
            len(inside) == len(before["placement_target"]) + 1
            and inside[:-1] == before["placement_target"],
            "one device was added to the chain", repr(inside),
        )  # fmt: skip
        for key, path in parents.items():
            now = await _devices(run, track, path)
            chk.require(now == before[key], f"parent {path} is unchanged", repr(now))
        chk.info(case["id"], "Live loaded into the chain; no parent insertion happened")
        return
    if record["state"] != "unknown" or record.get("reason") != "landed_outside_target":
        raise Abort(f"{case['id']}: load ended {record['state']} ({record.get('reason')})")
    inside = await _devices(run, track, target)
    chk.require(inside == before["placement_target"], "the target chain is unchanged", repr(inside))
    expected = result["expected"]
    chk.require(expected["path"] == target, "the expected chain is reported", repr(expected))
    chk.require(bool(result["observed"]), "the actual location is reported")
    for seen in result["observed"]:
        now, at = await _devices(run, seen["track"], seen["path"]), seen["device_index"]
        chk.require(
            at < len(now) and now[at] == seen["class_name"],
            f"{seen['class_name']} is at {seen['path']}[{at}] as reported", repr(now),
        )  # fmt: skip
    chk.info(case["id"], "parent insertion detected and located; nothing was loaded again")
