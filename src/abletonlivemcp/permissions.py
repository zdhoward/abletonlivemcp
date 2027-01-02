"""Local capabilities, independent of tool visibility and the master read-only switch."""

from __future__ import annotations

PERMISSIONS = frozenset({"transport", "edit", "files", "delete"})
DEFAULT_PERMISSIONS = ["transport", "edit"]


def allowed_permissions(config: dict) -> frozenset[str]:
    """Legacy configs retain access; an explicit malformed list grants nothing."""
    if "permissions" not in config:
        return PERMISSIONS
    value = config["permissions"]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return frozenset()
    if set(value) - PERMISSIONS:
        return frozenset()
    return frozenset(value)


def deletes_by_chat(config: dict) -> bool:
    """True when the owner turned the delete form off: the assistant asks in the chat instead."""
    return config.get("confirm_deletes") == "chat"


def _field(item, name):
    return item.get(name) if isinstance(item, dict) else getattr(item, name, None)


# Tools that delete only for some arguments: (does this call delete?, what the human confirms).
# Such a call needs the "delete" permission and a human confirmation, like live_delete. The
# Remote Script repeats the same rule per bridge method (safety.DELETING).
DELETING = {
    "live_create_clips": (
        lambda a: a.get("if_exists") == "replace",
        "if_exists='replace' deletes the clip in every occupied target slot",
    ),
    "live_create_arrangement_clips": (
        lambda a: any(_field(c, "replace") for c in a.get("clips") or ()),
        "replace=True deletes the clips wholly inside that target's span",
    ),
    "live_set_cue_points": (
        lambda a: any(_field(c, "action") == "delete" for c in a.get("cues") or ()),
        "every cue with action 'delete' is removed",
    ),
    "live_set_device_extras": (
        lambda a: a.get("looper") == "clear",
        "looper='clear' discards what the Looper recorded",
    ),
}


def deletes(tool: str, args: dict | None) -> bool:
    """True when this call of ``tool`` with ``args`` deletes something."""
    if tool in {"live_delete", "live_revert_arrangement_clips"}:
        return True
    entry = DELETING.get(tool)
    return entry is not None and args is not None and bool(entry[0](args))


REVERT = "live_revert_arrangement_clips"
# The ``action`` a revert is checked with before its receipt was read in Live: enough to reach
# the preview (a read), never enough to write.
BEFORE_PLAN = "before_plan"


def required_permissions(
    tool: str, args: dict | None = None, action: str | None = None
) -> frozenset[str]:
    """``action`` is what the plan read in Live says this call does ("deletes" or "restores").
    Only a revert depends on it: its receipt kind is known to the bridge alone, so restoring
    edited MIDI needs "edit" and deleting created clips needs "delete" too, as the bridge
    enforces. An unread or unknown action counts as deleting."""
    if tool == REVERT:
        if action in ("restores", BEFORE_PLAN):
            return frozenset({"edit"})
        return frozenset({"edit", "delete"})
    if tool == "live_delete":
        return frozenset({"delete"})
    if tool in {
        "live_transport",
        "live_meter_range",
        "live_analyze_section",
        "live_launch",
        "live_view",
    }:
        return frozenset({"transport"})
    if tool == "live_bounce" and (args or {}).get("operation") is not None:
        return frozenset({"files"})
    if tool in {"live_record_automation", "live_bounce"}:
        return frozenset({"edit", "transport"})
    if tool == "live_edit_object":  # nothing says what a call does, so it needs them all
        return frozenset({"edit", "transport", "delete"})
    if tool in {
        "live_export_midi",
        "live_write_vital_preset",
        "live_write_serum_preset",
        "live_snapshot",
    }:
        return frozenset({"files"})
    if tool == "live_import_midi":
        return frozenset({"files", "edit"})
    if deletes(tool, args):
        return frozenset({"edit", "delete"})
    return frozenset({"edit"})
