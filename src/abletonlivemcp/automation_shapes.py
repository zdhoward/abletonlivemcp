"""Automation drawn as a shape: a ramp or a repeating wave, turned into points or steps."""

from __future__ import annotations

import math

from .errors import Invalid

MAX_ROWS = 512
WAVE_ROWS = 16  # per cycle


def _wave(kind: str, x: float) -> float:
    """Position ``x`` (0..1) of one cycle -> 0..1."""
    if kind == "sine":
        return (1.0 - math.cos(2.0 * math.pi * x)) / 2.0
    if kind == "triangle":
        return 2.0 * x if x < 0.5 else 2.0 - 2.0 * x
    if kind == "saw_up":
        return x
    if kind == "saw_down":
        return 1.0 - x
    return 1.0 if x < 0.5 else 0.0  # square


def _bend(x: float, bend: float) -> float:
    if abs(bend) < 1e-6:
        return x
    return math.expm1(bend * x) / math.expm1(bend)


def _rows(shape, start: float, end: float, per_cycle: int) -> list[float]:
    """The times the shape is read at."""
    if end <= start:
        raise Invalid("shape: 'end' must be after 'start'")
    if shape.kind == "ramp":
        count = 1 if not shape.bend else 32
    else:
        if shape.cycle is None:
            raise Invalid("shape.cycle (beats per repeat) is needed for a wave")
        count = math.ceil((end - start) / shape.cycle * per_cycle)
    if count > MAX_ROWS:
        raise Invalid(f"shape: {count} points; at most {MAX_ROWS}. Use a longer cycle or less time")
    return [start + i * (end - start) / count for i in range(count)]


def _value(shape, at: float, start: float, end: float) -> float:
    if shape.kind == "ramp":
        part = _bend((at - start) / (end - start), shape.bend)
    else:
        part = _wave(shape.kind, ((at - start) / shape.cycle + shape.phase + 1e-9) % 1.0)
    return shape.low + (shape.high - shape.low) * part


def points(shape, start: float, end: float) -> tuple[list[dict], bool]:
    """``(points, glide)`` for live_record_automation: a square holds, the others glide."""
    if shape.kind == "square":
        rows = _rows(shape, start, end, 2)
    else:
        rows = _rows(shape, start, end, WAVE_ROWS)
    out = [{"time": t, "value": _value(shape, t, start, end)} for t in rows]
    if shape.kind != "square":  # glide to where the shape ends, just before the restore
        last = end - min(1e-3, (end - start) / 1000.0)
        out.append({"time": last, "value": _value(shape, last, start, end)})
    return out, shape.kind != "square"


def steps(shape, start: float, end: float) -> list[dict]:
    """Steps for a Session clip envelope, each holding the value at its middle."""
    rows = _rows(shape, start, end, 2 if shape.kind == "square" else 2 * WAVE_ROWS)
    if shape.kind == "ramp" and len(rows) == 1:
        rows = [start + i * (end - start) / 64 for i in range(64)]
    size = (end - start) / len(rows)
    return [
        {"time": t, "length": size, "value": _value(shape, t + size / 2, start, end)} for t in rows
    ]
