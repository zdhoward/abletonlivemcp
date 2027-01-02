"""Serum 2 preset (.SerumPreset) codec: search headers, read and compare, write edited copies.

A file is the magic ``XferJson\\0``, a 64-bit length, a JSON header with the searchable text, two
32-bit numbers (decoded size, encoding 2) and one Zstandard frame holding a CBOR tree. The header's
``hash`` is the MD5 of that frame. The tree stores only what differs from Serum's defaults, in
``plainParams`` objects (the text "default" when nothing differs). Paths here leave that level out:
``Env0/kParamDecay``, ``FXRack0/FX/1/FXDistortion/kParamWet``.

Values are the numbers Serum stores, not its knob readings: their units and ranges are unpublished.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import struct
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .errors import Invalid

MAGIC = b"XferJson\0"
MAX_BYTES = 32 * 1024 * 1024  # the file, and separately its decoded tree
MAX_HEADER = 1024 * 1024
MAX_DEPTH = 48
MAX_FILES = 20_000
MAX_VALUES = 1500
MAX_DIFFERENCES = 300
LONG_LIST = 16  # longer number lists (curves, audio) are described, not printed

# Parameters a section may leave at Serum's default, without "kParam"; ":" marks a text value.
# Collected from presets saved by Serum 2.0 and 2.1, so it is not guaranteed to be complete.
_KNOWN = {
    "Oscillator": (
        "AutoSliceThreshold BaseTempo CoarsePit Detune DetuneMode: DetuneWid Enable End Fine "
        "HzOffset KeyZoneFold KeyZoneMax KeyZoneMin LinkLoopLength LoopCrossfade LoopEnd "
        "LoopEndsAtRelease LoopMode: LoopStart LoopStartLink ManualPositionMode Octave Pan "
        "Pitch PitchMode: PitchRatio PitchTrack Position RandomStart ScanBPMDivide ScanBPMRate "
        "ScanRange ScanRate SlicingEnabled: Start Type: Unison UnisonRange UnisonSpan "
        "UnisonStack: UnisonStereo UnisonWarp UnisonWarp2 VelocityZoneMax VelocityZoneMin "
        "Volume"
    ),
    "WTOsc": (
        "InitialPhase PhaseMemory: RandomPhase TablePos UnisonWTPos Warp Warp2 WarpMenu2: "
        "WarpMenu: WarpVar WarpVar2 XfadeMode"
    ),
    "SampleOsc": "Warp Warp2 WarpMenu2: WarpMenu: WarpVar2",
    "MultiSampleOsc": (
        "EnvAttack EnvDecay EnvDelay EnvHold EnvOverride EnvRelease EnvSustain RandomPhase "
        "TimbreShift VelTrack VelTrackOverride Warp Warp2 WarpMenu2: WarpMenu:"
    ),
    "GranularOsc": (
        "Density DensityMode: GrainLength RandomDir RandomGain RandomGrainLength RandomOffset "
        "RandomPan RandomPitch RandomWarp RandomWindowAmount RandomWindowSkew "
        "UnisonTrigPattern: Warp Warp2 WarpMenu2: WarpMenu: WindowParam WindowShape: WindowSkew"
    ),
    "SpectralOsc": (
        "FreqHi FreqLo PhaseLock SpecFltShift SpecFltWetDry Transients Warp Warp2 WarpMenu2: "
        "WarpMenu: WarpVar"
    ),
    "NoiseOsc": "Color Fine InitialPhase NoiseType: OneShot RandomPhase",
    "SubOsc": "ContiguousPhase InitialPhase Shape:",
    "VoiceFilter": "Drive Enable Freq KeyTrack LevelOut Pad Reso Stereo Type: Var Wet X Y",
    "Env": (
        "Attack BeatSync Curve1 Curve2 Curve3 Decay End Hold LegatoInverted Release Start "
        "Sustain VoiceStealRestart"
    ),
    "LFO": (
        "Anchored BeatSync DefaultMode Delay Direction Dotted GridX GridY Mode: Mono Phase Rate "
        "Rate10x Rise Smooth Swing Triplets Type:"
    ),
    "Macro": "Value",
    "ModSlot": (
        "Amount AuxCurve AuxCurveData AuxInverted Bipolar Bypass CurveIn CurveOut DelayBeatSync "
        "DelayOffset MainCurveData Out SmoothFall SmoothLink SmoothRise"
    ),
    "RoutingSlot": "FXBus1Level FXBus2Level FilterBalance RoutingDest: ViaEnv1",
    "Global": (
        "BendRangeDn BendRangeUp DirectVol FXBus1Dest FXBus1Vol FXBus2Dest FXBus2Vol Legato "
        "LimitSameNotePolyphony MasterVolume MidiOut: ModWheel MonoToggle NoteCurveApplyTuning "
        "Oversampling PitchExpressionApplyTuning PolyCount PortaAlways PortaScaled "
        "PortamentoCurve PortamentoTime Program S1Compatibility Swing Transpose "
        "UseUltraOnRender"
    ),
    "Arp": "ActiveClipID Enabled KeyZoneMax KeyZoneMin LaunchQuantize MidiSelectOctave",
    "FXDistortion": "BW Drive Freq LPHP LevelOut Mode: NumStages PrePost Wet",
    "FXFlanger": "BeatSync Depth Feedback LevelOut Rate Wet Width",
    "FXPhaser": "BeatSync Depth Depth2 Enable Feedback Freq LevelOut NumPoles Rate Wet Width",
    "FXChorus": "BeatSync Delay Delay2 Depth Feedback Filt FiltMode LevelOut Rate Wet",
    "FXDelay": (
        "BW BeatSync Enable Feedback Freq LevelOut Link Mode OffsetL OffsetR TimeL TimeR Wet"
    ),
    "FXComp": (
        "Attack CompensatedWetDry Deadband0 Deadband1 Deadband2 Enable Gain0 Gain1 Gain2 "
        "LevelOut Makeup Multiband Ratio Ratio0 Ratio1 Ratio2 RatioBelow RatioBelow0 "
        "RatioBelow1 RatioBelow2 Release Thresh ThreshUD0 ThreshUD1 ThreshUD2 Wet XoverHi "
        "XoverLow"
    ),
    "FXReverb": (
        "Delay Feedback Freq FreqB FreqC LevelOut Mode PreDelay PreDelayBeatSync Size Type: "
        "VintageScale VintageScaleB Wet Width"
    ),
    "FXEQ": "Freq1 Freq2 Gain1 Gain2 LevelOut Reso1 Reso2 Type1 Type2",
    "FXFilter": "Drive Freq LevelOut Pad Reso Stereo Type: Var Wet X Y",
    "FXHyperD": "Detune DimELevelOut DimESize DimEWet LevelOut Rate Retrig Unison Wet",
    "FXBode": (
        "BeatSync Blur DelayBalance DelayTime Feedback LevelOut MonoInput OutputMix OutputWidth "
        "Range Retrig Shift SwapAB Wet"
    ),
    "FXConv": (
        "Attack Damping Decay Enable IpTrim LevelOut MinPhase Predelay PredelayBeatSync Size "
        "Tone Wet"
    ),
    "FXUtils": "Balance HPF LFMono LFXover LPF LevelOut PolarityL PolarityR Wet Width",
}
KNOWN: dict[str, dict[str, type]] = {}
for _kind, _row in _KNOWN.items():
    KNOWN[_kind] = {
        f"kParam{word.rstrip(':')}": str if word.endswith(":") else float for word in _row.split()
    }
    if _kind.startswith("FX"):  # every effect has a power switch, stored only when it is off
        KNOWN[_kind]["kParamEnable"] = float
OSCILLATORS = ("A", "B", "C", "Noise", "Sub")
RACKS = ("Main", "Bus 1", "Bus 2")
ASSETS = (
    "relativePathToWT",
    "samplePathRelative",
    "sfzPathRelative",
    "relativePathToNoiseSample",
    "tableDisplayName",
)
SOURCES = {
    1: "Mod Wheel",
    **{2 + n: f"Env{n}" for n in range(4)},
    **{6 + n: f"LFO{n}" for n in range(10)},
    16: "Velocity",
    **{25 + n: f"Macro{n}" for n in range(8)},
}


@dataclass(frozen=True)
class Preset:
    header: dict
    tree: dict


# --- decoding --------------------------------------------------------------------------------


def _codecs():
    try:
        import cbor2
        import zstandard
    except ImportError as exc:
        raise Invalid(
            "Serum 2 presets need the optional 'serum' extra: "
            'pip install "zx-ableton-live-mcp[serum]"'
        ) from exc
    return cbor2, zstandard


def read_header(fh) -> dict:
    """The JSON header of an open preset; leaves the file position right after it."""
    start = fh.read(len(MAGIC) + 8)
    if start[: len(MAGIC)] != MAGIC:
        raise Invalid("not a Serum 2 preset: wrong file signature")
    if len(start) < len(MAGIC) + 8:
        raise Invalid("malformed preset: the file is truncated")
    size = struct.unpack_from("<Q", start, len(MAGIC))[0]
    if size > MAX_HEADER:
        raise Invalid("malformed preset: the header is too large")
    raw = fh.read(size)
    if len(raw) < size:
        raise Invalid("malformed preset: the file is truncated")
    try:
        header = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise Invalid("malformed preset: the header is not JSON") from exc
    if not isinstance(header, dict):
        raise Invalid("malformed preset: the header is not an object")
    if header.get("fileType", "SerumPreset") != "SerumPreset":
        raise Invalid("this Xfer file is not a Serum 2 preset")
    return header


def _check_tree(tree, size: int) -> None:
    """Plain data only. Every node takes a byte or more, so a tree with more nodes than bytes
    was built from shared references."""
    stack, seen = [(tree, 0)], 0
    while stack:
        node, depth = stack.pop()
        if depth > MAX_DEPTH:
            raise Invalid("malformed preset: nested too deeply")
        if isinstance(node, dict):
            if not all(isinstance(key, str) for key in node):
                raise Invalid("malformed preset: a field name is not text")
            children = node.values()
        elif isinstance(node, list):
            children = node
        elif isinstance(node, int) and node.bit_length() > 64:
            raise Invalid("malformed preset: a number is too large")
        elif node is None or isinstance(node, (int, float, str, bytes)):
            continue
        else:
            raise Invalid(f"unsupported value type in the preset: {type(node).__name__}")
        seen += len(node)
        if seen > size:
            raise Invalid("malformed preset: more values than the data can hold")
        stack.extend((child, depth + 1) for child in children)


def _unpack(raw: bytes) -> tuple[dict, bytes]:
    """The header and the decoded CBOR bytes, never inflating past the declared size."""
    _, zstandard = _codecs()
    fh = io.BytesIO(raw)
    header = read_header(fh)
    sizes = fh.read(8)
    if len(sizes) < 8:
        raise Invalid("malformed preset: the file is truncated")
    size, encoding = struct.unpack("<II", sizes)
    if encoding != 2:
        raise Invalid(f"unsupported preset encoding {encoding}")
    if size > MAX_BYTES:
        raise Invalid(f"the preset decodes to more than {MAX_BYTES} bytes")
    try:
        with zstandard.ZstdDecompressor(max_window_size=MAX_BYTES).stream_reader(fh) as reader:
            body = reader.read(size + 1)
    except zstandard.ZstdError as exc:
        raise Invalid("malformed preset: the compressed data is damaged") from exc
    if len(body) != size:
        raise Invalid("malformed preset: the data is truncated or its size is wrong")
    return header, body


def parse(raw: bytes) -> Preset:
    cbor2, _ = _codecs()
    header, body = _unpack(raw)
    try:
        tree = cbor2.loads(body)
    except Exception as exc:  # the decoder raises many types on hostile data
        raise Invalid("malformed preset: the data is not valid CBOR") from exc
    if not isinstance(tree, dict):
        raise Invalid("malformed preset: the data is not an object")
    _check_tree(tree, len(body))
    return Preset(header, tree)


def load(path: Path) -> Preset:
    if not path.is_file():
        raise Invalid(f"no such file: {path}")
    try:
        with open(path, "rb") as fh:
            raw = fh.read(MAX_BYTES + 1)
    except OSError as exc:
        raise Invalid(f"cannot read {path}: {exc.strerror}") from exc
    if len(raw) > MAX_BYTES:
        raise Invalid(f"file larger than {MAX_BYTES} bytes")
    return parse(raw)


# --- searching -------------------------------------------------------------------------------

_headers: dict[str, tuple[tuple[int, int], dict | None]] = {}


def _text(value, limit: int = 300) -> str:
    return value[:limit] if isinstance(value, str) else ""


def about(header: dict) -> dict:
    """Preset text (written by the preset's author: untrusted)."""
    tags = header.get("tags")
    return {
        "name": _text(header.get("presetName")),
        "author": _text(header.get("presetAuthor")),
        "description": _text(header.get("presetDescription"), 1000),
        "tags": [_text(tag, 60) for tag in tags[:32]] if isinstance(tags, list) else [],
        "version": _text(header.get("productVersion"), 40),
    }


def _inside(path: Path, roots: list[Path]) -> bool:
    return any(root == path or root in path.parents for root in roots)


def _files(roots: list[Path]) -> Iterator[os.DirEntry]:
    """Preset files below the roots. Links that leave them are left out, as reading a file
    there would be refused."""
    stack, seen = list(reversed(roots)), set()
    while stack:
        folder = Path(os.path.realpath(stack.pop()))
        if folder in seen or not _inside(folder, roots):
            continue
        seen.add(folder)
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name.casefold())
        except OSError:
            continue
        stack += [Path(e.path) for e in reversed(entries) if e.is_dir()]
        for entry in entries:
            if not entry.name.lower().endswith((".serumpreset", ".fxp")) or not entry.is_file():
                continue
            if entry.is_symlink() and not _inside(Path(os.path.realpath(entry.path)), roots):
                continue
            yield entry


def _info(entry: os.DirEntry) -> dict | None:
    """The header text of one file, cached until its size or time changes; None: unreadable."""
    try:
        stat = entry.stat()
        stamp = (stat.st_size, stat.st_mtime_ns)
        cached = _headers.get(entry.path)
        if cached and cached[0] == stamp:
            return cached[1]
        with open(entry.path, "rb") as fh:
            info = about(read_header(fh))
    except OSError:
        return None
    except Invalid:
        info = None
    if len(_headers) >= 2 * MAX_FILES:
        _headers.clear()
    _headers[entry.path] = (stamp, info)
    return info


def find(roots: list[Path], query: str, limit: int, offset: int) -> dict:
    """Files whose name, folder or header text holds every word; file name matches come first."""
    if not any(root.is_dir() for root in roots):
        raise Invalid("none of the ABLETONLIVEMCP_SERUM_ROOTS folders exist")
    words, hits, scanned, unreadable, truncated = query.casefold().split(), [], 0, 0, False
    for entry in _files(roots):
        if scanned == MAX_FILES:
            truncated = True
            break
        scanned += 1
        path = Path(entry.path)
        row: dict = {"file": entry.path, "synth": "Serum 2"}
        if path.suffix.lower() == ".fxp":
            row["synth"] = "Serum 1"
        else:
            info = _info(entry)
            unreadable += info is None
            row |= info if info is not None else {"unreadable": True}
        root = next(root for root in roots if root in path.parents)
        text = [str(path.relative_to(root)), row.get("name", ""), row.get("author", "")]
        text += [row.get("description", ""), *row.get("tags", ())]
        haystack = "\n".join(text).casefold()
        if all(word in haystack for word in words):
            title = f"{path.stem}\n{row.get('name', '')}".casefold()
            hits.append((-sum(word in title for word in words), row))
    hits.sort(key=lambda hit: hit[0])  # stable: folder order within one rank
    page = [{k: v for k, v in row.items() if v} for _, row in hits[offset : offset + limit]]
    for row in page:
        if "description" in row:
            row["description"] = row["description"][:200]
    return {
        "presets": page,
        "total": len(hits),
        "next_offset": offset + limit if offset + limit < len(hits) else None,
        "files_searched": scanned,
        "files_truncated": truncated,
        "unreadable": unreadable,
    }


# --- reading ---------------------------------------------------------------------------------


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _plain(node) -> dict:
    return _dict(_dict(node).get("plainParams"))


def _join(path: str, key: str) -> str:
    key = key.replace("~", "~0").replace("/", "~1")
    return f"{path}/{key}" if path else key


def _leaves(node, path: str) -> Iterator[tuple[str, object]]:
    """Every stored value with its path; a list of plain values is one value."""
    if isinstance(node, dict):
        for key, child in node.items():
            if key != "plainParams":
                yield from _leaves(child, _join(path, key))
            elif isinstance(child, dict):
                for name, value in child.items():
                    short = name.startswith("kParam") and name not in node
                    yield from _leaves(value, _join(path if short else _join(path, key), name))
    elif isinstance(node, list) and any(isinstance(item, (dict, list)) for item in node):
        for index, child in enumerate(node):
            yield from _leaves(child, _join(path, str(index)))
    else:
        yield path, node


def _show(value):
    if isinstance(value, float):
        return float(f"{value:.6g}") if math.isfinite(value) else str(value)
    if isinstance(value, str):
        return value if len(value) <= 200 else f"{value[:200]}... ({len(value)} characters)"
    if isinstance(value, bytes):
        return f"({len(value)} bytes)"
    if isinstance(value, list):
        if len(value) > LONG_LIST:
            return f"(list of {len(value)} values)"
        return [_show(item) for item in value]
    return value


def _values(node, path: str) -> dict:
    """What the section's own parameters change from Serum's defaults."""
    return {_join(path, name): _show(value) for name, value in _plain(node).items()}


def _on(node, default: bool) -> bool:
    return bool(_plain(node).get("kParamEnable", default))


def _step(node, part: str):
    """(found, child) for one path segment."""
    if isinstance(node, dict):
        key = part.replace("~1", "/").replace("~0", "~")
        return key in node, node.get(key)
    if isinstance(node, list) and part.isascii() and part.isdigit() and len(part) < 9:
        if int(part) < len(node):
            return True, node[int(part)]
    return False, None


def _node(tree: dict, path: str):
    """The node at a section path; an empty path is the whole tree."""
    node = tree
    for part in path.split("/") if path else ():
        found, node = _step(node, part)
        if not found:
            raise Invalid(f"this preset has no section {path[:120]!r}")
    return node


def _stored(tree: dict, path: str):
    section, _, name = path.rpartition("/")
    node = _node(tree, section)
    found, value = _step(node, name)
    return value if found else _plain(node).get(name)


def _destination(tree: dict, slot: dict) -> str:
    """The path a modulation slot points at, or its raw name when the target is not stored."""
    kind, number = slot.get("destModuleTypeString"), slot.get("destModuleID")
    section = f"{_text(kind, 60)}{number if isinstance(number, int) else ''}"
    if section not in tree and isinstance(kind, str) and isinstance(number, int):
        if section in _dict(tree.get(f"Oscillator{number}")):
            section = f"Oscillator{number}/{section}"
        elif kind.startswith("FX"):  # numbered 100 per rack
            section = f"FXRack{number // 100}/FX/{number % 100}/{kind}"
    return _join(section, _text(slot.get("destModuleParamName"), 80)) or "not set"


def _source(number) -> str | None:
    if not isinstance(number, int) or not number:
        return None
    return SOURCES.get(number, f"source {number}")


def modulations(tree: dict) -> list[dict]:
    rows = []
    for n in range(64):
        slot = _dict(tree.get(f"ModSlot{n}"))
        ends = slot.get("source")
        if not isinstance(ends, list) or not ends or not _source(ends[0]):
            continue
        row = {"section": f"ModSlot{n}", "source": _source(ends[0])}
        if len(ends) > 1 and _source(ends[1]):
            row["scaled_by"] = _source(ends[1])
        row["destination"] = _destination(tree, slot)
        rows.append({**row, "values": _values(slot, f"ModSlot{n}")})
    return rows


def _engine(tree: dict, n: int) -> str:
    """The oscillator type in use; its settings are in the section <type>Osc<n>."""
    if n >= 3:
        return OSCILLATORS[n]
    stored = _plain(tree.get(f"Oscillator{n}")).get("kParamType")
    return _text(stored, 60).removeprefix("kOsc_") or "WT"


def _oscillator(tree: dict, n: int) -> dict:
    section, mode = f"Oscillator{n}", _engine(tree, n)
    node = _dict(tree.get(section))
    engine = _dict(node.get(f"{mode}Osc{n}"))
    row = {"name": OSCILLATORS[n], "section": section, "on": _on(node, n == 0)}
    if row["on"]:
        row["mode"] = "Wavetable" if mode == "WT" else mode
        asset = next((engine[key] for key in ASSETS if _text(engine.get(key))), None)
        if asset:
            row["asset"] = _show(asset)
        row["values"] = _values(node, section) | _values(engine, f"{section}/{mode}Osc{n}")
    return row


def effects(tree: dict) -> list[dict]:
    rows = []
    for n, rack in enumerate(RACKS):
        chain = _dict(tree.get(f"FXRack{n}")).get("FX")
        for index, slot in enumerate(chain if isinstance(chain, list) else ()):
            for kind, node in _dict(slot).items():
                if kind.startswith("FX") and isinstance(node, dict):
                    section = f"FXRack{n}/FX/{index}/{kind}"
                    row = {"rack": rack, "section": section, "on": _on(node, True)}
                    rows.append({**row, "values": _values(node, section)})
    return rows


def summary(preset: Preset) -> dict:
    """The parts that shape the sound, each with the values that differ from Serum's defaults."""
    tree, links = preset.tree, modulations(preset.tree)
    sources = {row[key] for row in links for key in ("source", "scaled_by") if key in row}
    filters = []
    for section in ("VoiceFilter0", "VoiceFilter1"):
        node = tree.get(section)
        row = {"section": section, "on": _on(node, False)}
        filters.append({**row, "values": _values(node, section)} if row["on"] else row)
    envelopes = [
        {"section": name, "values": _values(tree.get(name), name)}
        for name in (f"Env{n}" for n in range(4))
        if name == "Env0" or name in sources
    ]
    lfos = []
    for name in (f"LFO{n}" for n in range(10)):
        if name in sources:
            node = _dict(tree.get(name))
            shape = _text(node.get("curveDisplayName"))
            row = {"section": name, "values": _values(node, name)}
            lfos.append({**row, "shape": shape} if shape else row)
    macros = []
    for name in (f"Macro{n}" for n in range(8)):
        node = _dict(tree.get(name))
        if _text(node.get("name")) or name in sources:
            row = {"section": name, "name": _text(node.get("name"), 80)}
            macros.append({**row, "values": _values(node, name)})
    voicing = {}
    for name in ("Global0", *(f"RoutingSlot{n}" for n in range(7)), "Arp0", "ClipPlayer0"):
        voicing |= _values(tree.get(name), name)
    return {
        "oscillators": [_oscillator(tree, n) for n in range(5)],
        "filters": filters,
        "envelopes": envelopes,
        "lfos": lfos,
        "effects": effects(tree),
        "macros": macros,
        "modulations": links,
        "voicing": voicing,
    }


def sections_available(tree: dict) -> list[str]:
    """Top-level sections; numbered ones as a range, such as ModSlot0-63."""
    groups: dict[str, list[int]] = {}
    for name, node in tree.items():
        if isinstance(node, (dict, list)):
            kind = name.rstrip("0123456789")
            if len(name) - len(kind) > 9:
                kind = name
            groups.setdefault(kind, []).append(int(name[len(kind) :] or -1))
    out = []
    for kind, found in groups.items():
        numbers = sorted(n for n in found if n >= 0)
        out += [kind] if -1 in found else []
        if len(numbers) > 1 and numbers[-1] - numbers[0] == len(numbers) - 1:
            out.append(f"{kind}{numbers[0]}-{numbers[-1]}")
        else:
            out += [f"{kind}{n}" for n in numbers]
    return [name[:80] for name in out[:200]]


def _known(section: str) -> dict[str, type]:
    names = [part for part in section.split("/") if not part.isdigit()]
    name = names[-1] if names else ""
    return KNOWN.get(name) or KNOWN.get(name.rstrip("0123456789")) or {}


def _unset(node, path: str) -> Iterator[tuple[str, list[str]]]:
    """Known parameters each section leaves at Serum's default."""
    if isinstance(node, dict):
        missing = [name for name in _known(path) if name not in _plain(node)]
        if "plainParams" in node and missing:
            yield path, missing
        for key, child in node.items():
            if key != "plainParams":
                yield from _unset(child, _join(path, key))
    elif isinstance(node, list):
        for index, child in enumerate(node[:LONG_LIST]):
            yield from _unset(child, _join(path, str(index)))


def stored(preset: Preset, sections: list[str]) -> dict:
    """Everything stored in the given sections, and the known names they leave at default."""
    values, unset, truncated = {}, {}, False
    for section in sections:
        node = _node(preset.tree, section)
        for path, value in _leaves(node, section):
            if len(values) >= MAX_VALUES:
                truncated = True
                break
            values[path] = _show(value)
        unset |= _unset(node, section)
    return {"values": values, "at_default": unset, "truncated": truncated}


def compare(preset: Preset, other: Preset, sections: list[str] | None) -> dict:
    """Stored values that differ. A side without the key leaves that value at Serum's default."""

    def collect(tree: dict) -> dict:
        found = {}
        for section in chosen:
            try:
                node = _node(tree, section)
            except Invalid:
                absent.append(section)
                continue
            found |= {p: v for p, v in _leaves(node, section) if "kUIParam" not in p}
        return found

    names = [name for name in {**preset.tree, **other.tree} if name not in preset.header]
    chosen = list(dict.fromkeys(sections or [_join("", name) for name in names]))
    absent: list[str] = []
    mine, theirs = collect(preset.tree), collect(other.tree)
    for section in chosen:
        if absent.count(section) == 2:
            raise Invalid(f"neither preset has a section {section[:120]!r}")
    rows, total = [], 0
    for path in dict.fromkeys([*mine, *theirs]):
        if path in mine and path in theirs and mine[path] == theirs[path]:
            continue
        total += 1
        if len(rows) < MAX_DIFFERENCES:
            row: dict = {"path": path}
            row |= {"this": _show(mine[path])} if path in mine else {}
            row |= {"other": _show(theirs[path])} if path in theirs else {}
            rows.append(row)
    return {"differences": rows, "total": total, "truncated": total > len(rows)}


# --- editing ---------------------------------------------------------------------------------


def _coerce(path: str, value, kind: type):
    """`value` as the stored type; another type refuses."""
    if kind is bool:
        if isinstance(value, bool):
            return value
        raise Invalid(f"'{path}' is stored as true or false")
    if kind is str:
        if isinstance(value, str) and len(value) <= 500:
            return value
        raise Invalid(f"'{path}' is stored as text (up to 500 characters)")
    if kind not in (int, float):
        raise Invalid(f"'{path}' does not hold a single value")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise Invalid(f"'{path}' is stored as a number (a switch is 1 or 0)")
    if kind is int and (value != int(value) or int(value).bit_length() > 63):
        raise Invalid(f"'{path}' is stored as a whole number")
    return kind(value)


def _set(tree: dict, path: str, value) -> tuple[object, object]:
    """Set one value in place; returns (before, after). Before is None at Serum's default."""
    section, _, name = path.rpartition("/")
    unknown = Invalid(f"unknown path {path[:120]!r}: use a path from live_get_serum_preset")
    try:
        node = _node(tree, section)
    except Invalid:
        raise unknown from None
    top = section.split("/")[0]
    if top.startswith("ModSlot") and not _dict(tree[top]).get("source"):
        raise Invalid(f"'{path[:120]}': that modulation slot is not connected")
    found, old = _step(node, name)
    if not found and name.startswith("kParam") and "plainParams" in _dict(node):
        plain = _plain(node)
        if name not in plain:
            if name not in _known(section):
                raise unknown
            new = _coerce(path, value, _known(section)[name])
            node["plainParams"] = dict(sorted({**plain, name: new}.items()))  # as Serum orders it
            return None, new
        node, old = plain, plain[name]
    elif not found:
        raise unknown
    key = int(name) if isinstance(node, list) else name.replace("~1", "/").replace("~0", "~")
    node[key] = _coerce(path, value, type(old))
    return old, node[key]


def edit(
    preset: Preset,
    changes: dict,
    name: str | None = None,
    author: str | None = None,
    description: str | None = None,
) -> tuple[Preset, list[dict]]:
    """Apply changes to `preset` itself (the caller's own decoded copy); every other field stays."""
    texts = {"presetName": name, "presetAuthor": author, "presetDescription": description}
    given = {key: text for key, text in texts.items() if text is not None}
    if not changes and not given:
        raise Invalid("give at least one change, or a new name, author or description")
    rows = []
    for path, value in changes.items():
        if path.split("/")[0] in {*preset.header, *texts}:
            raise Invalid(f"'{path[:120]}' describes the file: use name, author or description")
        before, after = _set(preset.tree, path, value)
        rows.append({"path": path, "before": _show(before), "after": after})
    for row in rows:
        if _stored(preset.tree, row["path"]) != row["after"]:
            raise Invalid(f"'{row['path'][:120]}' is given twice, written in two ways")
    preset.tree.update(given)
    return Preset({**preset.header, **given}, preset.tree), rows


def warnings(preset: Preset, paths: list[str]) -> list[str]:
    """Edits that may not be heard as given."""
    tree, out = preset.tree, []
    modulated: dict[str, list[str]] = {}
    for row in modulations(tree):
        modulated.setdefault(row["destination"], []).append(row["source"])
    off = [f"Oscillator{n}/" for n in range(5) if not _on(tree.get(f"Oscillator{n}"), n == 0)]
    off += [f"VoiceFilter{n}/" for n in range(2) if not _on(tree.get(f"VoiceFilter{n}"), False)]
    off += [f"{row['section']}/" for row in effects(tree) if not row["on"]]
    for path in paths:
        parts = path.split("/")
        if not parts[-1].startswith("kParam"):
            out.append(f"{path}: not a parameter; related fields were not updated")
        elif isinstance(_stored(tree, path), str):
            out.append(f"{path}: the text was not checked against Serum's choices")
        for section in off:
            if path.startswith(section) and path != f"{section}kParamEnable":
                out.append(f"{path}: no effect while {section[:-1]} is off")
        if len(parts) > 2 and parts[0] in ("Oscillator0", "Oscillator1", "Oscillator2"):
            n = int(parts[0][-1])
            if "Osc" in parts[1] and parts[1] != f"{_engine(tree, n)}Osc{n}":
                out.append(f"{path}: no effect while the oscillator uses {_engine(tree, n)}Osc{n}")
        if path in modulated:
            out.append(f"{path}: also modulated by {', '.join(modulated[path])}")
    return out


def encode(preset: Preset) -> bytes:
    cbor2, zstandard = _codecs()
    try:
        body = cbor2.dumps(preset.tree)
        frame = zstandard.ZstdCompressor().compress(body)
        header = dict(preset.header)
        if "hash" in header:
            header["hash"] = hashlib.md5(frame, usedforsecurity=False).hexdigest()
        text = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (ValueError, RecursionError, cbor2.CBOREncodeError) as exc:
        raise Invalid("the preset holds text or values that cannot be written back") from exc
    if len(body) > MAX_BYTES or len(text) > MAX_HEADER:
        raise Invalid(f"the copy would hold more than {MAX_BYTES} bytes")
    sizes = struct.pack("<II", len(body), 2)
    return MAGIC + struct.pack("<Q", len(text)) + text + sizes + frame


def _same(data: bytes, preset: Preset) -> bool:
    """Compare encoded trees: that also tells 1 from 1.0 and true, which == does not."""
    cbor2, _ = _codecs()
    found = parse(data)
    plain = [{k: v for k, v in p.header.items() if k != "hash"} for p in (found, preset)]
    return plain[0] == plain[1] and cbor2.dumps(found.tree) == cbor2.dumps(preset.tree)


def save_new(preset: Preset, path: Path) -> dict:
    """Write a NEW file and prove it: the bytes read back must decode to exactly `preset`."""
    data = encode(preset)
    if not path.parent.is_dir():
        raise Invalid(f"no such directory: {path.parent}")
    try:
        fh = open(path, "xb")  # x: never overwrite
    except FileExistsError as exc:
        raise Invalid(f"{path} exists; only new files are written") from exc
    except OSError as exc:
        raise Invalid(f"cannot create {path}: {exc.strerror}") from exc
    try:
        with fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        written = path.read_bytes()
        if written != data or not _same(written, preset):
            raise Invalid("the written copy did not read back as expected; it was removed")
    except BaseException as exc:
        path.unlink(missing_ok=True)  # this call created it
        if isinstance(exc, OSError):
            raise Invalid(f"writing {path} failed: {exc.strerror}; nothing was kept") from exc
        raise
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
