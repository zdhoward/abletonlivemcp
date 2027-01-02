"""Device extras domain: what a device has beside its parameters.

Plugin presets, A/B compare and latency; the built-in devices' own properties (wavetables,
impulse responses, voice and routing modes); the Compressor's side-chain source; the Looper's
buttons; Wavetable's modulation matrix. Every write is its own capability and refuses before the
native call. ``PROPERTIES`` was read from every Live 12.4.17 Suite device.
"""

import re

from .core import Invalid
from .dom_common import READ, SUPPORTED, UNVERIFIED, WRITE, _index, _same, owner_node, require
from .dom_common import unsupported as unsupported_error
from .dom_devices import _get, locate_device

PRESET_LIMIT = 128
NAME_LIMIT = 256
CHOICE_LIMIT = 512
WRITE_LIMIT = 32

CAPABILITIES = {
    "devx.preset_select": (UNVERIFIED, "P-15 unrun: PluginDevice.selected_preset_index"),
    "devx.ab_compare": (UNVERIFIED, "not probed: Device A/B compare (12.x)"),
    "devx.properties": (SUPPORTED, "properties of the built-in device classes"),
    "devx.sidechain": (SUPPORTED, "CompressorDevice.input_routing_type and channel"),
    "devx.looper": (SUPPORTED, "LooperDevice functions"),
    "devx.modulation": (SUPPORTED, "WavetableDevice modulation matrix"),
}

# In the order they are written: a category decides what the index after it means.
PROPERTIES = (
    "edit_mode", "global_mode", "oversample",  # EQ Eight
    "ir_category_index", "ir_file_index", "ir_attack_time", "ir_decay_time", "ir_size_factor",
    "ir_time_shaping_on",  # Hybrid Reverb
    "overdub_after_record", "record_length_index",  # Looper
    "env_listen", "routing_mode_index",  # Roar
    "frequency_dial_mode", "midi_gate", "mod_mode", "polyphony",  # Spectral Resonator
    "pitch_mode", "pitch_mode_index", "pitch_bend_range", "note_pitch_bend_range",
    "mono_poly", "poly_voices", "voice_mode_index", "voice_count_index",
    "selected_engine", "unison_voices",  # Meld
    "filter_routing", "unison_mode", "unison_voice_count",  # Wavetable
    "oscillator_1_effect_mode", "oscillator_2_effect_mode",
    "oscillator_1_wavetable_category", "oscillator_1_wavetable_index",
    "oscillator_2_wavetable_category", "oscillator_2_wavetable_index",
)  # fmt: skip
MATRIX = re.compile(r"mod_matrix_[a-z0-9_]{1,40}_index\Z")  # Drift
CHOICES = {
    "oscillator_1_wavetable_category": "oscillator_wavetable_categories",
    "oscillator_2_wavetable_category": "oscillator_wavetable_categories",
    "oscillator_1_wavetable_index": "oscillator_1_wavetables",
    "oscillator_2_wavetable_index": "oscillator_2_wavetables",
}
DECIDED_BY = {
    "ir_file_index": "ir_category_index",
    "oscillator_1_wavetable_index": "oscillator_1_wavetable_category",
    "oscillator_2_wavetable_index": "oscillator_2_wavetable_category",
}
LOOPER_ACTIONS = (
    "record", "overdub", "play", "stop", "clear", "undo", "double_speed", "half_speed",
    "double_length", "half_length",
)  # fmt: skip
NO_INPUT = "No Input"
SWITCH = "S/C On"
AB_ACTIONS = ("save", "a", "b")


def _texts(values, cap):
    out = [str(v) for v in list(values or ())[:cap]]
    return out, len(list(values or ())) > cap


# ---- properties -------------------------------------------------------------------------------


def _names(dev):
    matrix = [n for n in dir(dev) if MATRIX.match(n)] if hasattr(dev, MATRIX_MARK) else []
    return [n for n in PROPERTIES if hasattr(dev, n)] + matrix


MATRIX_MARK = "mod_matrix_source_1_index"


def _choices(dev, name):
    base = name[:-6] if name.endswith("_index") else name
    values = _get(dev, CHOICES.get(name, base + "_list"))
    return None if values is None else [str(v) for v in list(values)[:CHOICE_LIMIT]]


def _plain(value):
    return value if isinstance(value, (bool, float)) or value is None else int(value)


def _property(dev, name):
    row = {"value": _plain(_get(dev, name))}
    choices = _choices(dev, name)
    if choices is not None:
        row["choices"] = choices
        if isinstance(row["value"], int) and 0 <= row["value"] < len(choices):
            row["name"] = choices[row["value"]]
    return row


def _value(dev, name, value):
    """The raw value for ``value``: a choice's name or index, a number or a bool."""
    now, choices = _get(dev, name), _choices(dev, name)
    if isinstance(value, str):
        found = [i for i, c in enumerate(choices or ()) if c.lower() == value.lower()]
        if len(found) != 1:
            shown = (choices or [])[:40]
            raise Invalid(f"{name}: {value[:80]!r} is not one of its choices {shown}")
        return found[0]
    if isinstance(now, bool) or isinstance(value, bool):
        if not (isinstance(now, bool) and isinstance(value, bool)):
            wanted = "true or false" if isinstance(now, bool) else "a number"
            raise Invalid(f"{name}: needs {wanted}")
        return value
    if not isinstance(value, (int, float)):
        raise Invalid(f"{name}: give a number, true/false or a choice's name")
    if isinstance(now, float):
        return float(value)
    if value != int(value) or (choices is not None and not 0 <= value < len(choices)):
        limit = f" below {len(choices)}" if choices else ""
        raise Invalid(f"{name}: needs a whole number{limit}")
    return int(value)


def _property_steps(ctx, dev, wanted):
    known = _names(dev)
    if not isinstance(wanted, dict) or not 1 <= len(wanted) <= WRITE_LIMIT:
        raise Invalid(f"'properties' must be an object of 1..{WRITE_LIMIT} names")
    for name in wanted:
        if name not in known:
            raise Invalid(f"properties: {str(name)[:64]!r} is not one of this device's {known}")
    require(ctx, "devx.properties")
    steps = []
    for name in [n for n in known if n in wanted]:
        value = wanted[name]
        # The names of an index belong to the category before it, which this call changes too.
        if DECIDED_BY.get(name) not in wanted:
            value = _value(dev, name, value)

        def write(name=name, value=value):
            setattr(dev, name, _value(dev, name, value))
            row = _property(dev, name)
            row.pop("choices", None)
            return {"property": name, **row}

        steps.append(write)
    return steps


# ---- side-chain -------------------------------------------------------------------------------


def _switch(dev):
    return next((p for p in dev.parameters if p.name == SWITCH), None)


def _sidechain(dev):
    switch = _switch(dev)
    if switch is None:
        return None
    out = {"on": bool(switch.value), "source_settable": hasattr(dev, "input_routing_type")}
    if out["source_settable"]:
        out["source"] = dev.input_routing_type.display_name
        out["channel"] = dev.input_routing_channel.display_name
        out["sources"] = [t.display_name for t in dev.available_input_routing_types][:NAME_LIMIT]
        out["channels"] = [c.display_name for c in dev.available_input_routing_channels]
    return out


def _sidechain_step(ctx, dev, spec):
    """``{"source": track selector | display name | None, "channel": name?}``; None: off."""
    if not isinstance(spec, dict) or "source" not in spec:
        raise Invalid("'sidechain' must be {source, channel?}")
    if not hasattr(dev, "input_routing_type"):
        raise unsupported_error(
            "devx.sidechain", "Live lets scripts choose the side-chain source on Compressor only"
        )
    switch = _switch(dev)
    require(ctx, "devx.sidechain", ((dev, "available_input_routing_types"),))
    source, channel = spec["source"], spec.get("channel")
    types = list(dev.available_input_routing_types)
    if source is None:
        found = [x for x in types if x.display_name == NO_INPUT]
    elif isinstance(source, str) and source != "master" and not source.startswith("return:"):
        found = [x for x in types if x.display_name == source]
    else:
        track = owner_node(ctx.song, source)[1]
        found = [x for x in types if _same(getattr(x, "attached_object", None), track)]
    if len(found) != 1:
        names = [x.display_name for x in types][:60]
        raise Invalid(
            f"sidechain.source: Live offers {len(found)} inputs for {source!r} (a track without "
            f"audio is not one); it offers {names}"
        )
    if channel is not None and not isinstance(channel, str):
        raise Invalid("sidechain.channel must be a name such as 'Post FX'")

    def write():
        dev.input_routing_type = found[0]
        if channel is not None:
            taps = [c for c in dev.available_input_routing_channels if c.display_name == channel]
            if len(taps) != 1:
                names = [c.display_name for c in dev.available_input_routing_channels]
                raise Invalid(f"sidechain.channel: {channel!r} is not one of {names}")
            dev.input_routing_channel = taps[0]
        if switch is not None:
            switch.value = 0.0 if source is None else 1.0
        row = _sidechain(dev)
        row.pop("sources")
        return {"sidechain": row}

    return write


# ---- Wavetable modulation ---------------------------------------------------------------------


def _sources():
    """``{name: enum value}`` of Wavetable's modulation sources; empty outside Live."""
    try:
        import Live  # noqa: PLC0415 - only inside Live

        names = Live.WavetableDevice.ModulationSource.names
        return {str(k): v for k, v in names.items() if str(k) != "count"}
    except (ImportError, AttributeError):
        return {}


def _modulation(dev):
    targets = [str(n) for n in dev.visible_modulation_target_names]
    sources, rows = _sources(), []
    for i, target in enumerate(targets):
        for name, source in sources.items():
            amount = dev.get_modulation_value(i, source)
            if abs(amount) > 1e-6:
                rows.append({"parameter": target, "source": name, "amount": amount})
    return {"targets": targets, "sources": sorted(sources), "amounts": rows}


def _modulation_steps(ctx, dev, wanted):
    if not isinstance(wanted, list) or not 1 <= len(wanted) <= WRITE_LIMIT:
        raise Invalid(f"'modulation' must list 1..{WRITE_LIMIT} entries")
    if not hasattr(dev, "set_modulation_value"):
        raise Invalid("only Wavetable has a modulation matrix scripts can write")
    require(ctx, "devx.modulation", ((dev, "add_parameter_to_modulation_matrix"),))
    sources, steps = _sources(), []
    for i, item in enumerate(wanted):
        where = f"modulation[{i}]"
        if not isinstance(item, dict):
            raise Invalid(f"{where}: must be {{parameter, source, amount}}")
        param = next((p for p in dev.parameters if p.name == item.get("parameter")), None)
        if param is None:
            raise Invalid(f"{where}: the device has no parameter {item.get('parameter')!r}")
        if not dev.is_parameter_modulatable(param):
            raise Invalid(f"{where}: {item.get('parameter')!r} cannot be modulated")
        if item.get("source") not in sources:
            raise Invalid(f"{where}.source: must be one of {sorted(sources)}")
        amount = item.get("amount")
        if isinstance(amount, bool) or not isinstance(amount, (int, float)) or abs(amount) > 1:
            raise Invalid(f"{where}.amount: must be -1..1")

        def write(param=param, source=item["source"], amount=float(amount)):
            row = dev.add_parameter_to_modulation_matrix(param)
            dev.set_modulation_value(row, sources[source], amount)
            now = dev.get_modulation_value(row, sources[source])
            return {"modulation": {"parameter": param.name, "source": source, "amount": now}}

        steps.append(write)
    return steps


# ---- the two methods --------------------------------------------------------------------------


def device_extras(ctx, p):
    dev = locate_device(ctx.song, p)[-1][1]
    out = {
        "name": dev.name,
        "class_name": dev.class_name,
        "class_display_name": _get(dev, "class_display_name"),
        "latency_samples": _get(dev, "latency_in_samples"),
        "latency_ms": _get(dev, "latency_in_ms"),
        "can_compare_ab": _get(dev, "can_compare_ab"),
        "using_preset_b": _get(dev, "is_using_compare_preset_b"),
    }
    presets = _get(dev, "presets")
    if presets is not None:
        out["presets"], out["presets_truncated"] = _texts(presets, PRESET_LIMIT)
        out["selected_preset_index"] = _get(dev, "selected_preset_index")
    names = _get(dev, "get_parameter_names")
    if callable(names):
        try:
            out["plugin_parameter_names"], out["names_truncated"] = _texts(names(), NAME_LIMIT)
        except Exception as exc:  # noqa: BLE001 - a read reports it, never fails the device read
            out["plugin_parameter_names_error"] = f"{type(exc).__name__}"
    found = _names(dev)
    if found:
        out["properties"] = {name: _property(dev, name) for name in found}
    side = _sidechain(dev)
    if side is not None:
        out["sidechain"] = side
    if hasattr(dev, "export_to_clip_slot"):
        out["looper_actions"] = list(LOOPER_ACTIONS)
    if hasattr(dev, "visible_modulation_target_names"):
        out["modulation"] = _modulation(dev)
    return out


def _preset_step(ctx, dev, index):
    require(ctx, "devx.preset_select", ((dev, "selected_preset_index"), (dev, "presets")))
    index = _index(index, "preset_index", len(dev.presets))

    def write():
        dev.selected_preset_index = index
        return {"selected_preset_index": dev.selected_preset_index}

    return write


def _compare_step(ctx, dev, action):
    if action not in AB_ACTIONS:
        raise Invalid(f"compare must be one of {list(AB_ACTIONS)}")
    save = action == "save"
    member = "save_preset_to_compare_ab_slot" if save else "is_using_compare_preset_b"
    require(ctx, "devx.ab_compare", ((dev, member),))
    if not _get(dev, "can_compare_ab", False):
        raise Invalid("this device cannot compare A/B")

    def write():
        if save:
            dev.save_preset_to_compare_ab_slot()
            return {"saved": True}
        dev.is_using_compare_preset_b = action == "b"
        return {"using_preset_b": dev.is_using_compare_preset_b}

    return write


def _looper_step(ctx, dev, action):
    if action not in LOOPER_ACTIONS:
        raise Invalid(f"looper must be one of {list(LOOPER_ACTIONS)}")
    if not hasattr(dev, "export_to_clip_slot"):
        raise Invalid("'looper' needs a Looper")
    require(ctx, "devx.looper", ((dev, action),))

    def write():
        getattr(dev, action)()
        return {"looper": action}

    return write


def set_device_extras(ctx, p, t):
    """``device`` + any of ``preset_index`` (plugin preset), ``compare`` (save|a|b),
    ``properties`` ``{name: value}``, ``sidechain``, ``modulation``, ``looper``."""
    dev = t["device"].obj
    steps, caps = [], []
    if p.get("preset_index") is not None:
        steps.append(_preset_step(ctx, dev, p["preset_index"]))
        caps.append("devx.preset_select")
    if p.get("compare") is not None:
        steps.append(_compare_step(ctx, dev, p["compare"]))
        caps.append("devx.ab_compare")
    if p.get("properties") is not None:
        steps += _property_steps(ctx, dev, p["properties"])
    if p.get("sidechain") is not None:
        steps.append(_sidechain_step(ctx, dev, p["sidechain"]))
    if p.get("modulation") is not None:
        steps += _modulation_steps(ctx, dev, p["modulation"])
    if p.get("looper") is not None:
        steps.append(_looper_step(ctx, dev, p["looper"]))
    if not steps:
        raise Invalid("set_device_extras sets nothing")
    out, rows = {}, []
    for i, write in enumerate(steps):  # pass 1 has validated them all
        try:
            row = write()
        except Exception as exc:  # noqa: BLE001 - a receipt for the earlier ones, not a raise
            out["stopped_at"] = {"step": i, "error": f"{type(exc).__name__}: {exc}"[:300]}
            break
        if "property" in row or "modulation" in row:
            rows.append(row)
        else:
            out.update(row)
    if rows:
        out["results"] = rows
    out["status"] = "partial" if "stopped_at" in out else "complete"
    out["unverified"] = caps
    return out


METHODS = {
    "device_extras": (device_extras, READ, None),
    "set_device_extras": (set_device_extras, WRITE, (("device", "device"),)),
}
