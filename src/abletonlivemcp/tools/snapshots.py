"""Toolset `snapshots`: keep the sound of a Set (mixer and device parameters) and go back to it.

A snapshot is a JSON file in the private data directory (``ABLETONLIVEMCP_DATA_DIR`` or
``~/.abletonlivemcp/data``), so it outlives the session and never touches the Live Set. It holds
what Live exposes as parameters; sounds inside a plugin that are not parameters are not in it.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from .. import chain
from ..errors import Invalid
from ..labelstore import data_dir
from ..models import TrackSel
from ..models_control import owner_kind
from ..server import _call, _create, _overwrite, _untrusted, issue_refs
from .devices import all_params, loc

SnapshotName = Annotated[str, StringConstraints(pattern=r"^[\w][\w .\-]{0,63}$")]
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_FILES = 500
MAX_DEPTH = 4  # racks inside racks
MAX_ROWS = 200
BATCH = 32
RESERVED = re.compile(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?\Z")


def _folder() -> Path:
    return data_dir() / "snapshots"


def _file(name: str) -> Path:
    if RESERVED.match(name) or name.endswith((".", " ")):
        raise Invalid(f"{name!r} cannot be a file name")
    return _folder() / f"{name}.json"


def _load(name: str) -> dict:
    path = _file(name)
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            raise Invalid(f"{path} is too large")
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise Invalid(f"there is no snapshot {name!r}; action='list' shows them") from None
    except (OSError, ValueError) as exc:
        raise Invalid(f"cannot read {path}: {exc}") from exc
    if not isinstance(value, dict) or value.get("version") != 1:
        raise Invalid(f"{path} is not a snapshot")
    return value


def _save(name: str, value: dict) -> Path:
    path = _file(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(value, ensure_ascii=False)
    if len(text.encode("utf-8")) > MAX_FILE_BYTES:
        raise Invalid("the snapshot is too large; give fewer tracks")
    if len(list(path.parent.glob("*.json"))) >= MAX_FILES:
        raise Invalid(f"{path.parent} already holds {MAX_FILES} snapshots")
    try:
        with open(path, "x", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        raise Invalid(f"a snapshot {name!r} exists; choose another name") from None
    return path


def _devices(track, path: list[int], depth: int = 0) -> list[dict]:
    out = []
    for dev in _call("device_list", loc(track, path))["devices"]:
        where = [*path, dev["index"]]
        row = {"path": where, "name": dev["name"], "class_name": dev["class_name"]}
        _head, params, complete = all_params(track, where)
        row["parameters"] = [[q["index"], q["name"], q["value"], q["display"]] for q in params]
        if not complete:
            row["truncated"] = True
        out.append(row)
        if depth < MAX_DEPTH:
            for c in range(dev.get("chains") or 0):
                out += _devices(track, [*where, c], depth + 1)
    return out


def _mixer(row: dict) -> dict:
    """What live_set_mixer can write back, from a get_tracks mixer row."""
    m = row["mixer"]
    out = {"pan": m.get("pan"), "sends": [s["value"] for s in m.get("sends") or ()]}
    out["volume"] = (m.get("volume") or {}).get("value")
    if row["kind"] != "master":
        out["activator"] = m.get("activator")
    return out


def _take(tracks) -> list[dict]:
    """The sound of the listed tracks (None: every track, return and Main) as it is now."""
    if tracks is None:
        first = _call("get_tracks", {"include": ["mixer"]})
        rows = first["tracks"]
        have = {r["track"] for r in rows}
        missing = [i for i in range(first["track_count"]) if i not in have]
        for at in range(0, len(missing), 32):
            ask = {"tracks": missing[at : at + 32], "include": ["mixer"]}
            rows += _call("get_tracks", ask)["tracks"]
    else:
        rows = _call("get_tracks", {"tracks": tracks, "include": ["mixer"]})["tracks"]
    return [
        {
            "track": r["track"],
            "name": r["name"],
            "kind": r["kind"],
            "mixer": _mixer(r),
            "devices": _devices(r["track"], []),
        }
        for r in rows
    ]


def _near(a, b) -> bool:
    if isinstance(a, bool) or isinstance(b, bool) or a is None or b is None:
        return a == b
    return abs(a - b) <= 1e-5 * max(1.0, abs(a), abs(b))


def _pair(saved: list[dict], now: list[dict]) -> tuple[list[tuple[dict, dict]], list[str]]:
    """Saved tracks with today's: the same place and name, else the only track of that name."""
    pairs, missing = [], []
    for old in saved:
        hit = [n for n in now if n["track"] == old["track"] and n["name"] == old["name"]]
        hit = hit or [n for n in now if n["name"] == old["name"] and n["kind"] == old["kind"]]
        if old["kind"] == "master":
            hit = [n for n in now if n["kind"] == "master"]
        if len(hit) == 1:
            pairs.append((old, hit[0]))
        else:
            missing.append(f"track {old['name']!r}: {len(hit)} tracks match")
    return pairs, missing


def _differences(old: dict, new: dict) -> tuple[list[dict], list[str]]:
    """Each changed value of one track, as ``{track, name, mixer|device.., was, now}``."""
    rows, missing = [], []
    head = {"track": new["track"], "name": new["name"]}
    for key in ("volume", "pan", "activator"):
        if not _near(old["mixer"].get(key), new["mixer"].get(key)):
            was, now = old["mixer"].get(key), new["mixer"].get(key)
            rows.append({**head, "mixer": key, "was": was, "now": now})
    pairs = zip(old["mixer"]["sends"], new["mixer"]["sends"], strict=False)
    for i, (was, now) in enumerate(pairs):
        if not _near(was, now):
            rows.append({**head, "mixer": "send", "send": i, "was": was, "now": now})
    here = {tuple(d["path"]): d for d in new["devices"]}
    for dev in old["devices"]:
        found = here.get(tuple(dev["path"]))
        if found is None or any(found[k] != dev[k] for k in ("class_name", "name")):
            missing.append(f"device {dev['name']!r} of track {old['name']!r} is not at its place")
            continue
        current = {(i, n): (v, d) for i, n, v, d in found["parameters"]}
        for index, name, was, display in dev["parameters"]:
            if (index, name) not in current:
                missing.append(f"{dev['name']!r} no longer shows parameter {name!r}")
                continue
            now, shown = current[index, name]
            if not _near(was, now):
                rows.append(
                    {
                        **head,
                        "path": dev["path"],
                        "device": dev["name"],
                        "parameter": name,
                        "index": index,
                        "was": was,
                        "was_display": display,
                        "now": now,
                        "now_display": shown,
                    }
                )
    return rows, missing


def _against(name: str, tracks) -> tuple[dict, list[dict], list[str]]:
    """Every difference between snapshot ``name`` and Live."""
    saved = _load(name)
    olds = saved["tracks"]
    now = _take(tracks)
    if tracks is not None:
        names = {(n["name"], n["kind"]) for n in now}
        olds = [o for o in olds if (o["name"], o["kind"]) in names]
        if not olds:
            raise Invalid(f"snapshot {name!r} holds none of those tracks")
    pairs, missing = _pair(olds, now)
    rows = []
    for old, new in pairs:
        changed, lost = _differences(old, new)
        rows += changed
        missing += lost
    return saved, rows, missing


@_create
def live_snapshot(
    action: Literal["save", "list", "compare"],
    name: SnapshotName | None = None,
    tracks: Annotated[list[TrackSel], Field(min_length=1, max_length=64)] | None = None,
) -> dict:
    """Keep the sound of the Set outside Live, to compare or return to later: save every track's
    mixer and device parameters (or only `tracks`) under a new `name`, list the snapshots, or
    compare one with Live now (each changed value: was, now). Clips, routing and hidden plugin
    state are not in it. live_recall_snapshot goes back."""
    if action == "list":
        files = sorted(_folder().glob("*.json"), key=lambda p: -p.stat().st_mtime)[:MAX_FILES]
        rows = []
        for f in files:
            info = f.stat()
            saved = datetime.fromtimestamp(info.st_mtime, timezone.utc)
            when = saved.isoformat("T", "seconds")
            rows.append({"name": f.stem, "saved": when, "bytes": info.st_size})
        return _untrusted({"snapshots": rows})
    if name is None:
        raise Invalid(f"action={action!r} needs 'name'")
    if action == "save":
        if _file(name).exists():
            raise Invalid(f"a snapshot {name!r} exists; choose another name")
        taken = _take(tracks)
        devices = [d for t in taken for d in t["devices"]]
        path = _save(name, {"version": 1, "tracks": taken})
        out = {"name": name, "file": str(path), "tracks": len(taken), "devices": len(devices)}
        out["parameters"] = sum(len(d["parameters"]) for d in devices)
        out["truncated"] = [d["name"] for d in devices if d.get("truncated")]
        return _untrusted(out)
    _saved, rows, missing = _against(name, tracks)
    out = {"name": name, "changed": len(rows), "changes": rows[:MAX_ROWS], "missing": missing}
    return _untrusted({**out, "truncated": len(rows) > MAX_ROWS})


def _recall_mixer(rows: list[dict]) -> int:
    edits: dict = {}
    for r in rows:
        edit = edits.setdefault(r["track"], {"name": r["name"]})
        if r["mixer"] == "send":
            edit.setdefault("sends", []).append({"send": r["send"], "value": r["was"]})
        else:
            edit[r["mixer"]] = r["was"]
    items = list(edits.items())
    for at in range(0, len(items), BATCH):
        part = items[at : at + BATCH]
        refs = issue_refs(
            [{"kind": owner_kind(t), "track": t, "expect_name": e["name"]} for t, e in part]
        )
        targets = [
            {**{k: v for k, v in e.items() if k != "name"}, "kind": r["kind"], "ref": r["ref"]}
            for r, (_t, e) in zip(refs, part, strict=True)
        ]
        _call("set_mixer", {"targets": targets})
    return len(rows)


def _recall_device(rows: list[dict]) -> tuple[int, list[str]]:
    """Write one device's saved values; a disabled or macro-controlled parameter is skipped."""
    where = loc(rows[0]["track"], rows[0]["path"])
    written, skipped = 0, []
    for at in range(0, len(rows), BATCH):
        part = rows[at : at + BATCH]
        ask = {"ref_selectors": [r["index"] for r in part]}
        _head, params = chain.read_parameters(_call, where, ask)
        writes = []
        for r in part:
            q = params[r["index"]] if r["index"] < len(params) else {}
            if q.get("name") != r["parameter"] or not q.get("is_enabled", True):
                skipped.append(f"{r['device']}: {r['parameter']}")
            elif not q["min"] <= r["was"] <= q["max"]:
                skipped.append(f"{r['device']}: {r['parameter']} (its range changed)")
            else:
                writes.append({"parameter": q["ref"], "value": r["was"]})
        if writes:
            _call("set_device_parameters", {"writes": writes})
            written += len(writes)
    return written, skipped


@_overwrite
def live_recall_snapshot(
    name: SnapshotName,
    tracks: Annotated[list[TrackSel], Field(min_length=1, max_length=64)] | None = None,
) -> dict:
    """Go back to the sound of snapshot `name` (whole, or only `tracks`): writes the mixer and
    device parameters that differ, then compares again and returns what is `left`. Devices that
    moved or are gone are in `missing`; nothing is added or deleted. Writing an automated
    parameter overrides its automation until it is re-enabled."""
    _saved, rows, missing = _against(name, tracks)
    written, skipped = _recall_mixer([r for r in rows if "mixer" in r]), []
    devices: dict = {}
    for r in rows:
        if "mixer" not in r:
            devices.setdefault((r["track"], tuple(r["path"])), []).append(r)
    for group in devices.values():
        done, refused = _recall_device(group)
        written += done
        skipped += refused
    left = _against(name, tracks)[1] if rows else []
    return _untrusted(
        {
            "name": name,
            "status": "partial" if left or missing else "complete",
            "written": written,
            "skipped": skipped[:MAX_ROWS],
            "missing": missing[:MAX_ROWS],
            "left": left[:MAX_ROWS],
        }
    )
