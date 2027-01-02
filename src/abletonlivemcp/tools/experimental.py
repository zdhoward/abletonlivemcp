"""Toolset `experimental` (never part of ``all``): read and edit any object of Live by its path."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field, StringConstraints

from ..errors import Invalid
from ..server import _call, _generation, _overwrite, _read, _untrusted

ObjectPath = Annotated[str, StringConstraints(min_length=3, max_length=512)]
Member = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")]


@_read
def live_get_object(
    path: ObjectPath,
    properties: Annotated[list[Member], Field(max_length=64)] | None = None,
    describe: bool = False,
) -> dict:
    """Read any object of Live by path, for what no other tool covers. Paths start with song or
    app and follow properties and list indices: "song tracks 0 devices 1", "song view". Give
    the `properties` to read, or describe=true to list every member with its value and the
    functions with Live's own signatures."""
    params: dict = {"path": path, "describe": describe}
    if properties:
        params["properties"] = properties
    return _untrusted(_call("object_read", params))


@_overwrite
def live_edit_object(
    path: ObjectPath,
    properties: dict[Member, Any] | None = None,
    function: Member | None = None,
    args: Annotated[list[Any], Field(max_length=16)] | None = None,
) -> dict:
    """Set `properties` of, or call one `function` on, any object of Live (path as in
    live_get_object). An argument that is a Live object is {"path": "song tracks 1"}. Nothing
    checks what a function does: prefer the dedicated tools, and read the signature first.
    Names that delete, clear, undo or answer dialogs refuse. Needs the edit, transport and
    delete permissions."""
    if bool(properties) == bool(function):
        raise Invalid("give either 'properties' or 'function'")
    params: dict = {"path": path, "generation": _generation()}
    if properties:
        params["properties"] = properties
    else:
        params.update(function=function, args=args or [])
    return _untrusted(_call("object_edit", params))
