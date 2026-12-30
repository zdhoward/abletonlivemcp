"""Device tools: device lists and parameters (nested, return, master), device state, moves."""

from __future__ import annotations

import uuid
from collections import OrderedDict
from typing import Annotated

from pydantic import Field, StringConstraints

from .. import chain
from ..bridge import BridgeError
from ..errors import Invalid
from ..models import DevicePath, RawValue, ResponseFormat, TrackSel
from ..models_devices import DeviceEdit, ParamWrite, container_kind
from ..server import (
    _call,
    _explain,
    _overwrite,
    _read,
    _untrusted,
    issue_refs,
    shape,
    unsupported,
)
from . import devices_visibility as vis

PARAMS_CONCISE = ("index", "name", "value", "display", "min", "max", "is_quantized", "items")
DEVICES_CONCISE = ("index", "name", "class_name", "type", "on", "rack", "drum_rack", "chains")
DEVICES_CONCISE += ("only_device_on",)
PAGE = 128
MAX_PAGES = 32  # a names filter reads at most 4096 parameters
MAX_NAMES = 64
UNTRUSTED = "live_object_text_untrusted"
ParamName = Annotated[str, StringConstraints(min_length=1, max_length=128)]


def loc(track, path) -> dict:
    return {"track": track, "path": list(path)} if path else {"track": track}


def at_device(path) -> bool:
    return bool(path) and len(path) % 2 == 1


def device_ref(track, path, expect_name: str | None = None) -> str:
    """A fresh device reference (name-checked when ``expect_name`` is given)."""
    if not at_device(path):
        raise Invalid("'path' must end at a device: [device] or [device, chain, device, ...]")
    sel = {"kind": "device", **loc(track, path)}
    if expect_name is not None:
        sel["expect_name"] = expect_name
    return issue_refs([sel])[0]["ref"]


@_read
def live_get_device_parameters(
    track: TrackSel,
    path: DevicePath | None = None,
    offset: int = 0,
    limit: int = PAGE,
    response_format: ResponseFormat = "concise",
    names: Annotated[list[ParamName], Field(max_length=MAX_NAMES)] | None = None,
) -> dict:
    """No path, or a path ending at a chain index or "pad:N": list the devices there. A path
    ending at a device ([d] or [d, chain, d, ...]): the device header and its parameters
    (value, range, display, items, default), paged (limit <= 128). track: index, "return:N"
    or "master". names: only those parameters (case-insensitive, all pages; unmatched
    names in missing). Rack macros and chains: live_get_rack; drum pads: live_get_drum_rack
    (opt-in toolsets)."""
    if not at_device(path):
        if names is not None:
            raise Invalid("'names' needs a path ending at a device")
        info = _call("device_list", loc(track, path))
        vis.mark_listing(info["devices"])
        info["devices"] = shape(info["devices"], response_format, DEVICES_CONCISE)
        return _untrusted(info)
    if not 1 <= limit <= PAGE or offset < 0:
        raise Invalid(f"'offset' must be >= 0 and 'limit' 1..{PAGE}")
    concise = PARAMS_CONCISE + ("default",)
    if names is not None:
        if offset:
            raise Invalid("'names' reads every page; leave 'offset' at 0")
        device, rows, missing = _named_params(track, path, names)
        out = {"parameters": shape(rows, response_format, concise), "next_offset": None}
        out["missing"] = missing
    else:
        device, rows = _param_page(track, path, offset, limit)
        more = len(rows) == limit
        if offset == 0 and (not more or limit > 1):
            _flag_only_device_on(device, rows)
        out = {
            "parameters": shape(rows, response_format, concise),
            "next_offset": offset + len(rows) if more else None,
        }
    return _untrusted({"device": device, **out} if device is not None else out)


def _flag_only_device_on(device: dict | None, rows: list[dict]) -> None:
    """``device.visibility`` when a plugin's whole parameter list is Device On: its other
    controls are not absent, only invisible to Live."""
    if device and device.get("class_name") in vis.PLUGIN_CLASSES and vis.only_device_on(rows):
        device["visibility"] = vis.visibility(device["class_name"], 1, True)


def all_params(track, path) -> tuple[dict | None, list[dict], bool]:
    """Every parameter row (at most MAX_PAGES pages) and whether that was all of them."""
    device, rows = _param_page(track, path, 0, PAGE)
    size = len(rows)
    for page in range(1, MAX_PAGES):
        if size < PAGE:
            break
        _head, more = _param_page(track, path, page * PAGE, PAGE)
        rows, size = rows + more, len(more)
    return device, rows, size < PAGE


def _named_params(track, path, names: list[str]) -> tuple[dict | None, list[dict], list[str]]:
    """Every page (at most MAX_PAGES), filtered to the requested names (case-insensitive)."""
    wanted = {n.strip().casefold() for n in names}
    candidates = set(wanted)
    device, found = None, []
    for page in range(MAX_PAGES):
        head, rows = _param_page(track, path, page * PAGE, PAGE)
        if page == 0:
            device = head
            _flag_only_device_on(device, rows)
            for (cls, role), (alias, _) in chain.CONTROL_ROLES.items():
                if device and device.get("class_name") == cls and role in wanted:
                    candidates.add(alias.casefold())
        found += [r for r in rows if str(r.get("name", "")).strip().casefold() in candidates]
        if len(rows) < PAGE:
            break
    else:  # budget spent with pages left: unsearched names are not "missing"
        raise Invalid(
            f"'names' searches at most {MAX_PAGES * PAGE} parameters; this device has more, "
            "page with offset/limit instead"
        )
    seen = {str(r.get("name", "")).strip().casefold() for r in found}
    cls = (device or {}).get("class_name")
    for name in wanted - seen:
        if (cls, name) not in chain.CONTROL_ROLES:
            continue
        try:
            row = chain.resolve_parameter(found, name, cls)
        except chain.ChainError:
            continue
        wanted.add(row["name"].casefold())
        seen.add(name)
    found = [r for r in found if str(r.get("name", "")).strip().casefold() in wanted]
    missing = [n for n in dict.fromkeys(names) if n.strip().casefold() not in seen]
    return device, found, missing


def tidy_display(text):
    """Strip Live's display text and collapse a doubled trailing unit ("4.00dB dB" -> "4.00dB")."""
    if not isinstance(text, str):
        return text
    text = text.strip()
    parts = text.rsplit(None, 1)
    if len(parts) == 2:
        head, unit = parts
        prev = head.split()[-1]
        numeric = prev[:1].isdigit() or (prev[:1] in "-+." and prev[1:2].isdigit())
        if numeric and not any(c.isdigit() for c in unit) and prev.endswith(unit):
            return head.rstrip()
    return text


def _param_page(track, path, offset: int, limit: int) -> tuple[dict | None, list[dict]]:
    """One page of parameter rows (refs dropped, display tidied) and the device header (None
    from a Remote Script that predates ``with_device``)."""
    where = {**loc(track, path), "offset": offset, "limit": limit, "with_device": True}
    where["omit_refs"] = True
    reply = _call("device_parameters", where)
    device, rows = (
        (None, reply) if isinstance(reply, list) else (reply["device"], reply["parameters"])
    )
    rows = [{k: v for k, v in r.items() if k != "ref"} for r in rows]
    for r in rows:
        if "display" in r:
            r["display"] = tidy_display(r["display"])
    return device, rows


def _target(value):
    return {"raw": value.raw} if isinstance(value, RawValue) else value


def _special_rows(rows: list[dict], kinds: list[str]) -> list[dict]:
    return [
        {"name": r["name"], "requested": k, "actual": r["display"], "actual_raw": r["value"],
         "exact": True, "off_target": False, "raw": False}
        for r, k in zip(rows, kinds, strict=True)
    ]  # fmt: skip


_restores: OrderedDict[str, tuple[dict, list[dict]]] = OrderedDict()


def _restore_parameters(token, writes):
    """Return the same MCP result shape for edits and restores, including older bridges."""
    reply = _call("restore_device_parameters", {"writes": writes})
    _restores.pop(token, None)
    rows = []
    problems = []
    for item, row in zip(writes, reply["results"], strict=False):
        exact = row["exact"]
        if not exact:
            problems.append(f"{row['name']}: restored value differs from original")
        rows.append(
            {
                "name": row["name"],
                "requested": {"raw": item["value"]},
                "actual": row.get("display"),
                "actual_raw": row["value"],
                "exact": exact,
                "off_target": not exact,
                "raw": True,
                "original": {"value": item["expected"]},
            }
        )
    if len(rows) != len(writes):
        problems.append("Incomplete restore. Read the device back before making further edits.")
    return {
        **reply,
        "status": "partial" if problems else reply["status"],
        "results": rows,
        "problems": problems,
        "unverified": reply.get("unverified", []),
    }


@_overwrite
def live_set_device_parameters(
    track: TrackSel,
    path: DevicePath,
    settings: list[ParamWrite] | None = None,
    restore: str | None = None,
) -> dict:
    """Set 1..32 parameters of one device, by name or index. value: a display target ("-18 dB",
    4, "Vocal", true) solved against Live's display, or {"raw": x}; or reset (default) or
    re_enable_automation. Results show actual vs requested and `exact`. Disabled or
    macro-controlled parameters are refused.
    To undo exposed value edits pass rollback.receipt as restore instead of settings.
    Requires unchanged values and original refs. Automation and hidden state excluded."""
    if restore is not None:
        entry = _restores.get(restore)
        if settings is not None or not entry or entry[0] != loc(track, path):
            raise Invalid("use a current restore receipt alone on its original device")
        return _restore_parameters(restore, entry[1])
    if not settings or not 1 <= len(settings) <= 32:
        raise Invalid("'settings' must hold 1..32 items")
    where = loc(track, path)
    if not at_device(path):
        raise Invalid("'path' must end at a device")
    selectors = [
        s.parameter.lower() if isinstance(s.parameter, str) else s.parameter for s in settings
    ]
    selectors.extend(
        alias.lower() for (_, role), (alias, _) in chain.CONTROL_ROLES.items() if role in selectors
    )
    page = _call("device_parameters", {**where, "with_device": True, "ref_selectors": selectors})
    params = page if isinstance(page, list) else page["parameters"]
    cls = None if isinstance(page, list) else page["device"].get("class_name")
    items, special, kinds = [], [], []
    for s in settings:
        if isinstance(s.parameter, int):
            if s.parameter >= len(params):
                raise Invalid(f"parameter {s.parameter} does not exist ({len(params)})")
            q = params[s.parameter]
        else:
            q = chain.resolve_parameter(params, s.parameter, cls)
        if not q.get("is_enabled", True):
            raise Invalid(f"{q['name']!r} is disabled or controlled elsewhere")
        modes = [s.value is not None, s.reset, s.re_enable_automation]
        if sum(modes) != 1:
            raise Invalid(f"{q['name']!r}: give exactly one of value, reset, re_enable_automation")
        if s.value is not None:
            items.append((q, _target(s.value)))
            continue
        kind = "reset" if s.reset else "re_enable_automation"
        special.append({"parameter": q["ref"], kind: True})
        kinds.append(kind)
    results, unverified = [], []
    undo: dict[str, dict] = {}
    excluded = []

    def record(method, args):
        try:
            reply = _call(method, args)
        except BridgeError as exc:
            if method == "set_device_parameters" and exc.may_have_applied:
                uncertain = {w["parameter"] for w in args["writes"]}
                excluded.extend(q["name"] for q, _ in items if q["ref"] in uncertain)
            raise
        if method == "set_device_parameters":
            for item, row in zip(args["writes"], reply["results"], strict=True):
                key = item["parameter"]
                if "previous" in row:
                    undo.setdefault(key, {"parameter": key, "value": row["previous"]})
                    undo[key]["expected"] = row["value"]
                else:
                    excluded.append(row["name"])
        return reply

    def receipt():
        if excluded:
            return {
                "rollback_unavailable": {
                    "reason": "Automation, missing originals or uncertain writes prevent restore",
                    "parameters": excluded,
                }
            }
        if not undo:
            return {}
        token = uuid.uuid4().hex
        _restores[token] = (where, list(reversed(undo.values())))
        if len(_restores) > 64:
            _restores.popitem(last=False)
        return {"rollback": {"receipt": token, "parameters": len(undo)}}

    if special:  # first: a refusal here is still "not applied"
        reply = record("set_device_parameters", {"writes": special})
        results += _special_rows(reply["results"], kinds)
        unverified += reply.get("unverified", [])
    problems: list[str] = []
    try:
        if items:
            done, problems = chain.set_parameters(record, where, items)
            results += done
    except chain.WriteInterrupted as exc:
        if not results and not exc.results:
            raise exc.cause from exc
        return {
            **receipt(),
            "status": "partial",
            "results": results + exc.results,
            "problems": exc.problems + [_explain(exc.cause)],
            "unverified": unverified,
        }
    ok = not problems and all(r["exact"] for r in results)
    return {
        **receipt(),
        "status": "complete" if ok else "partial",
        "results": results,
        "problems": problems,
        "unverified": unverified,
    }


@_overwrite
def live_set_devices(targets: list[DeviceEdit]) -> dict:
    """Turn devices on/off, rename or collapse them (1..64 targets, each its track + path to a
    device; optional expect_name). All are validated before any write; the receipt has
    per-item outcomes and `unverified` abilities.
    Parameter values: live_set_device_parameters."""
    if not 1 <= len(targets) <= 64:
        raise Invalid("'targets' must hold 1..64 devices")
    selectors = []
    for t in targets:
        if not at_device(t.path):
            raise Invalid("every 'path' must end at a device")
        if t.on is None and t.name is None and t.collapsed is None:
            raise Invalid("each target sets on, name or collapsed")
        sel = {"kind": "device", **loc(t.track, t.path)}
        if t.expect_name is not None:
            sel["expect_name"] = t.expect_name
        selectors.append(sel)
    refs = issue_refs(selectors)
    items = []
    for t, r in zip(targets, refs, strict=True):
        item = {"ref": r["ref"]}
        if t.expect_name is not None:
            item["expect_name"] = t.expect_name
        item.update(
            {k: getattr(t, k) for k in ("on", "name", "collapsed") if getattr(t, k) is not None}
        )
        items.append(item)
    return {**_call("set_devices", {"targets": items}), "provenance": UNTRUSTED}


@_overwrite
def live_move_device(
    track: TrackSel,
    path: DevicePath,
    to_track: TrackSel,
    to_path: DevicePath | None = None,
    position: int | None = None,
    expect_name: str | None = None,
) -> dict:
    """Move one device to another track/return/master, or into a rack chain or drum pad
    (to_path ending at a chain index or "pad:N"); position defaults to the end. Reordering
    within the same container is refused (Live 12.2). Verified at the destination."""
    if not at_device(path):
        raise Invalid("'path' must end at a device")
    if to_path and at_device(to_path):
        raise Invalid("'to_path' must end at a chain index or 'pad:N'")
    if to_track == track and list(to_path or []) == list(path[:-1]):
        raise unsupported("device reorder", "Live 12.2 refuses moves within one container (P-04)")
    if position is not None and position < 0:
        raise Invalid("'position' must be >= 0")
    dest_kind = container_kind(to_track, to_path)
    sel = {"kind": "device", **loc(track, path)}
    if expect_name is not None:
        sel["expect_name"] = expect_name
    dev, dest = issue_refs([sel, {"kind": dest_kind, **loc(to_track, to_path)}])
    first = {"kind": "device", "ref": dev["ref"]}
    if expect_name is not None:
        first["expect_name"] = expect_name
    params = {"targets": [first, {"kind": dest_kind, "ref": dest["ref"]}]}
    if position is not None:
        params["position"] = position
    return {**_call("move_device", params), "provenance": UNTRUSTED}
