"""What Live's exposed parameters can and cannot say about a device (pure helpers, no tools).

A plugin exposes only the parameters configured for Live, sometimes just ``Device On``. The rest
of its state is invisible here, so every report carries ``hidden_state: not_verified`` and a
matching fingerprint means only that the exposed settings match.
"""

from __future__ import annotations

import collections
import hashlib
import json
import re

from ..errors import Invalid

PLUGIN_CLASSES = ("PluginDevice", "AuPluginDevice")
HIDDEN = "not_verified"
KEEP = 32  # fingerprints whose settings stay in memory, so a comparison can name changes
MAX_NAMES = 64
_FINGERPRINT = re.compile(r"exposed1:[0-9a-f]{32}")
_seen: collections.OrderedDict[str, list] = collections.OrderedDict()


def visibility(class_name, exposed: int, only_device_on: bool) -> dict:
    return {
        "plugin": class_name in PLUGIN_CLASSES,
        "exposed_parameters": exposed,
        "only_device_on": only_device_on,
        "hidden_state": HIDDEN,
    }


def only_device_on(rows: list[dict]) -> bool:
    return len(rows) == 1 and rows[0].get("name") == "Device On"


def mark_listing(rows: list[dict]) -> None:
    """Flag plugins in a device list that expose nothing but Device On (``on`` is that one)."""
    for r in rows:
        if r.get("class_name") in PLUGIN_CLASSES and r.get("parameters") == 1:
            if r.get("on") is not None:
                r["only_device_on"] = True


def not_exposed(plugin_names, rows: list[dict]) -> list[str]:
    """Names the plugin reports that have no parameter in Live."""
    present = {str(r.get("name", "")).strip().casefold() for r in rows}
    return [n for n in dict.fromkeys(plugin_names) if n.strip().casefold() not in present]


def fingerprint(class_name, rows: list[dict]) -> str:
    """Hash of the exposed settings; remembers them so ``compare`` can name what changed."""
    settings = [[r["name"], round(float(r["value"]), 6)] for r in rows]
    text = json.dumps([class_name, settings], ensure_ascii=False, separators=(",", ":"))
    key = "exposed1:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]
    _seen[key] = settings
    _seen.move_to_end(key)
    while len(_seen) > KEEP:
        _seen.popitem(last=False)
    return key


def check_fingerprint(value: str) -> None:
    if not _FINGERPRINT.fullmatch(value):
        raise Invalid("'compare_to' must be a fingerprint from live_get_device_extras")


def compare(before: str, after: str, rows: list[dict]) -> dict:
    """``exposed_match``, ``exposed_differ``, or ``inconclusive`` when the only thing that
    matches is Device On. ``changed`` is None when the earlier settings are no longer in memory."""
    if before != after:
        result = "exposed_differ"
    elif not rows or only_device_on(rows):
        result = "inconclusive"
    else:
        result = "exposed_match"
    out = {"result": result, "hidden_state": HIDDEN, "changed": []}
    if before != after:
        old, new = _seen.get(before), _seen[after]
        out["changed"] = None if old is None else _changes(old, new)[:MAX_NAMES]
    return out


def _changes(old: list, new: list) -> list[dict]:
    """Differences by name and occurrence (names can repeat); None marks an absent side."""

    def keyed(settings):
        count: collections.Counter = collections.Counter()
        out = {}
        for name, value in settings:
            out[(name, count[name])] = value
            count[name] += 1
        return out

    a, b = keyed(old), keyed(new)
    return [
        {"name": k[0], "before": a.get(k), "after": b.get(k)}
        for k in dict.fromkeys([*a, *b])
        if a.get(k) != b.get(k)
    ]
