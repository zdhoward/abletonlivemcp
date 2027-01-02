"""Any object of Live's object model by path, for what no dedicated tool covers (opt-in toolset).

A path is written like a Max for Live LOM path: ``song tracks 0 devices 1``, ``app view``. Each
step is a public attribute or an index into a list; nothing is evaluated and no step is called.
``object_read`` returns values and, on request, every member with Live's own signature text.
``object_edit`` sets plain properties or calls one function.

There is no generic way to tell what a call does, so it needs the edit, transport and delete
permissions together, and every name that deletes, clears, undoes, answers a dialog or installs a
listener refuses: those go through the tools that ask first.
"""

import re

from .core import Invalid
from .dom_common import READ, WRITE, Refused, _same

ROOTS = ("song", "app")
MAX_STEPS = 24
MAX_ITEMS = 64
MAX_TEXT = 1024
MAX_MEMBERS = 400
NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{0,63}\Z")
# Old routing names: reading one fills Live's log with a deprecation warning.
DEPRECATED = re.compile(r"(current_)?(input|output)_(sub_)?routings?\Z")
BLOCKED = re.compile(r"delete|remove|clear|undo|redo|dialog|listener|control_surface|suggest|save")


def _name(text, where):
    if not isinstance(text, str) or not NAME.match(text):
        raise Invalid(f"{where}: {str(text)[:64]!r} is not a public member name")
    return text


def _member(obj, name, where):
    try:
        return getattr(obj, name)
    except AttributeError:
        raise Invalid(f"{where}: {type(obj).__name__} has no {name!r} here") from None
    except RuntimeError as exc:
        raise Invalid(f"{where}: Live refused to read {name!r}: {exc}") from None


def _is_list(value):
    return not isinstance(value, (str, bytes, dict)) and hasattr(value, "__len__")


def resolve(ctx, path):
    """``"song tracks 0"`` -> the object at the end."""
    steps = path.split() if isinstance(path, str) else []
    if not 1 <= len(steps) <= MAX_STEPS or steps[0] not in ROOTS:
        raise Invalid(f"'path' must start with {' or '.join(ROOTS)} (at most {MAX_STEPS} steps)")
    obj = ctx.song if steps[0] == "song" else ctx.app
    for i, step in enumerate(steps[1:], 1):
        where = f"path step {i}"
        if step.isdigit():
            if not _is_list(obj):
                raise Invalid(f"{where}: {' '.join(steps[:i])!r} is not a list")
            if int(step) >= len(obj):
                raise Invalid(f"{where}: index {step} is past the {len(obj)} items")
            obj = obj[int(step)]
        else:
            obj = _member(obj, _name(step, where), where)
            if callable(obj) and not hasattr(obj, "_live_ptr"):
                raise Invalid(f"{where}: {step!r} is a function; paths only follow properties")
        if obj is None:
            raise Invalid(f"{where}: {' '.join(steps[: i + 1])!r} is empty")
    return obj


def plain(value, depth=0):
    """A JSON value: scalars as they are, lists capped, a Live object as its type and name."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float, str)):
        if type(value) not in (int, float, str):  # an enum: its number and its name
            try:
                return {"value": int(value), "name": str(value)[:MAX_TEXT]}
            except (TypeError, ValueError):
                return str(value)[:MAX_TEXT]
        return value[:MAX_TEXT] if isinstance(value, str) else value
    if isinstance(value, dict) and depth < 2:
        return {str(k)[:64]: plain(v, depth + 1) for k, v in list(value.items())[:MAX_ITEMS]}
    if _is_list(value) and depth < 2:
        out = [plain(v, depth + 1) for v in list(value)[:MAX_ITEMS]]
        return out if len(value) <= MAX_ITEMS else {"items": out, "count": len(value)}
    row = {"object": type(value).__name__}
    for label in ("name", "display_name"):
        try:
            text = getattr(value, label)
        except Exception:  # noqa: BLE001 - most types have no name
            continue
        if isinstance(text, str):
            row["name"] = text[:MAX_TEXT]
            break
    return row


def _read(obj, name):
    try:
        return plain(getattr(obj, name))
    except Exception as exc:  # noqa: BLE001 - one unreadable property never hides the others
        return {"error": f"{type(exc).__name__}: {exc}"[:200]}


def _signature(obj, name):
    text = getattr(getattr(type(obj), name, None), "__doc__", None) or ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return next((line for line in lines if "->" in line), lines[0] if lines else "")[:200]


def object_read(ctx, p):
    """``path``; ``properties`` to read by name; ``describe`` lists every public member."""
    obj = resolve(ctx, p.get("path"))
    out = {"type": type(obj).__name__, "value": plain(obj)}
    names = p.get("properties") or []
    if not isinstance(names, list) or len(names) > MAX_ITEMS:
        raise Invalid(f"'properties' must be a list of at most {MAX_ITEMS} names")
    if names:
        out["properties"] = {n: _read(obj, _name(n, "properties")) for n in names}
    if p.get("describe") is True:
        values, functions = {}, {}
        names = [n for n in dir(obj) if NAME.match(n) and "listener" not in n]
        for name in [n for n in names if not DEPRECATED.match(n)][:MAX_MEMBERS]:
            try:
                member = getattr(obj, name)
            except Exception as exc:  # noqa: BLE001 - e.g. a property this track kind lacks
                values[name] = {"error": type(exc).__name__}
                continue
            if callable(member) and not hasattr(member, "_live_ptr"):
                functions[name] = _signature(obj, name)
            else:
                values[name] = plain(member, 1)
        out["members"], out["functions"] = values, functions
    return out


def _argument(ctx, value, where):
    """A scalar or list of scalars; ``{"path": "..."}`` passes the Live object found there."""
    if isinstance(value, dict):
        if set(value) != {"path"}:
            raise Invalid(f"{where}: an object argument is {{'path': '...'}}")
        return resolve(ctx, value["path"])
    if isinstance(value, list) and len(value) <= MAX_ITEMS:
        return tuple(_argument(ctx, v, where) for v in value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    raise Invalid(f"{where}: give a number, text, true/false, a list or {{'path': '...'}}")


def _writable(name, where):
    name = _name(name, where)
    if BLOCKED.search(name.lower()):
        raise Refused(
            "blocked_member", f"{where}: {name!r} can discard work; use the tool made for it"
        )
    return name


def object_edit(ctx, p, _t):
    """Either ``properties`` ``{name: value}`` or ``function`` with ``args``."""
    obj = resolve(ctx, p.get("path"))
    props, function = p.get("properties"), p.get("function")
    if bool(props) == bool(function):
        raise Invalid("give either 'properties' or 'function'")
    if function:
        name = _writable(function, "function")
        call = _member(obj, name, "function")
        if not callable(call):
            raise Invalid(f"function: {name!r} is a property")
        args = p.get("args") or []
        if not isinstance(args, list) or len(args) > 16:
            raise Invalid("'args' must be a list of at most 16 values")
        args = [_argument(ctx, a, f"args[{i}]") for i, a in enumerate(args)]
        try:
            return {"function": name, "returned": plain(call(*args))}
        except (TypeError, ValueError, RuntimeError) as exc:
            # Live's own argument check, or its refusal: the call may have begun.
            return {"function": name, "status": "unknown", "error": f"{exc}"[:600]}
    if not isinstance(props, dict) or len(props) > MAX_ITEMS:
        raise Invalid(f"'properties' must be an object of at most {MAX_ITEMS} names")
    steps = []
    for name, value in props.items():
        before = _member(obj, _writable(name, "properties"), "properties")
        if callable(before) and not hasattr(before, "_live_ptr"):
            raise Invalid(f"properties: {name!r} is a function")
        steps.append((name, before, _argument(ctx, value, f"properties.{name}")))
    rows, error = [], None
    for name, before, value in steps:
        try:
            setattr(obj, name, value)
        except Exception as exc:  # noqa: BLE001 - a receipt for the earlier ones, not a raise
            error = {"property": name, "error": f"{type(exc).__name__}: {exc}"[:300]}
            break
        now = _read(obj, name)
        same = isinstance(now, dict) or _same(getattr(obj, name), value)
        rows.append({"property": name, "was": plain(before), "value": now, "took": bool(same)})
    out = {"status": "complete" if error is None else "partial", "results": rows}
    if error:
        out["error"] = error
    return out


METHODS = {
    "object_read": (object_read, READ, None),
    "object_edit": (object_edit, WRITE, ()),
}
