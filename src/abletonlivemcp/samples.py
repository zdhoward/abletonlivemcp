"""Find sample files under explicit roots by name, folder, length, kind, key and tempo.

The listing is kept in memory for a short time. Facts come from the name first, then from cheap
header fields (WAV ``acid``, AIFF ``basc``, FLAC stream info). No audio is decoded, and Live's own
databases are never opened.
"""

from __future__ import annotations

import hashlib
import os
import re
import struct
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .als.paths import open_confined, plain_entries
from .audio_music import NOTES
from .errors import Invalid

SUFFIXES = (".wav", ".aif", ".aiff", ".aifc", ".flac", ".mp3", ".ogg", ".m4a")
MAX_FILES = 100_000
LIFETIME = 120  # seconds a listing is reused
HEADER_SECONDS, HASH_SECONDS = 15, 20  # work budgets of one call; the next call continues

_lock = threading.Lock()
_cache: dict = {}

_BPM = re.compile(r"(?<![\d.])(\d{2,3}(?:\.\d{1,2})?)[ _-]?bpm", re.I)
_NUMBER = re.compile(r"[1-9]\d{1,2}")
_SPLIT = re.compile(r"[\s_\-.,()\[\]{}]+")
_LONG_KEY = re.compile(r"([a-g])(#|b|sharp|flat)?(minor|major|min|maj)", re.I)
_SHORT_KEY = re.compile(r"([A-G])(#|b)?(m|M)?")
_MODES = {"m": "minor", "min": "minor", "minor": "minor", "maj": "major", "major": "major"}
_ONE_SHOT = re.compile(r"one[ _-]?shots?|(?<![a-z])hits?(?![a-z])", re.I)
_LOOP = re.compile(r"loop", re.I)


@dataclass
class Sample:
    path: str
    name: str
    place: str  # root folder name and the folders below it
    size: int
    added: float
    root: Path
    bpm: float | None = None
    key: tuple | None = None  # (pitch class, mode or None)
    kind: str | None = None
    header: dict | None = None  # None: not read yet
    hashes: dict = field(default_factory=dict)


def _pitch(letter, accidental):
    step = {"#": 1, "sharp": 1, "b": -1, "flat": -1}.get((accidental or "").lower(), 0)
    return (NOTES.index(letter.upper()) + step) % 12


def key_name(key) -> str | None:
    return None if key is None else " ".join(filter(None, (NOTES[key[0]], key[1])))


def parse_key(text: str) -> tuple:
    """A key the caller typed: "F# minor", "Gbm", "C"."""
    found = re.fullmatch(r"([a-g])(#|b)? ?(m|min|minor|maj|major)?", text.strip(), re.I)
    if not found:
        raise Invalid('key must look like "F# minor", "Gbm" or "C"')
    mode = found[3] or ""
    return _pitch(found[1], found[2]), "major" if mode == "M" else _MODES.get(mode.lower())


def _key_token(token, following):
    """(key, sure). A bare natural letter is not sure: names also use A, B, C as versions."""
    found = _LONG_KEY.fullmatch(token)
    if found:
        return (_pitch(found[1], found[2]), _MODES[found[3].lower()]), True
    found = _SHORT_KEY.fullmatch(token)
    if not found:
        return None, False
    mode = {"m": "minor", "M": "major"}.get(found[3])
    if mode is None and len(following) > 1:
        mode = _MODES.get(following.lower())
    return (_pitch(found[1], found[2]), mode), bool(found[2] or mode)


def parse_name(stem: str, place: str) -> tuple:
    """(bpm, key, kind) as far as the name and folders say."""
    tokens = [t for t in _SPLIT.split(stem) if t]
    kind = None
    for text in (stem, place):
        if kind is None and _LOOP.search(text):
            kind = "loop"
        elif kind is None and _ONE_SHOT.search(text):
            kind = "one_shot"
    tagged = _BPM.search(stem) or _BPM.search(place)
    bpm = float(tagged[1]) if tagged else None
    at = None
    for i, token in enumerate(tokens):
        if _BPM.fullmatch(token) or (token.lower() == "bpm" and i):
            at = i
        elif bpm is None and kind != "one_shot" and _NUMBER.fullmatch(token):
            # A bare number is a tempo before another word or in a loop; else it is a counter.
            if 60 <= int(token) <= 200 and (i < len(tokens) - 1 or kind == "loop"):
                bpm, at = float(token), i
    keys = [_key_token(t, n) for t, n in zip(tokens, [*tokens[1:], ""], strict=True)]
    key = next((k for k, sure in keys if sure), None)
    if key is None:
        for i, (found, _) in enumerate(keys):
            labelled = i and tokens[i - 1].lower() == "key"
            if found and (labelled or (at is not None and abs(i - at) <= 1)):
                key = found
                break
    if bpm is not None and not 40 <= bpm <= 300:
        bpm = None
    if kind is None and bpm is not None:
        kind = "loop"
    return bpm, key, kind


def _chunks(stream, size, order):
    at = 12
    for _ in range(64):
        stream.seek(at)
        head = stream.read(8)
        if len(head) < 8:
            return
        tag, length = struct.unpack(order + "4sI", head)
        length = min(length, size - at - 8)
        yield tag, length, b"" if tag in (b"data", b"SSND") else stream.read(min(length, 64))
        at += 8 + length + length % 2


def _wav(stream, size) -> dict:
    out, per_second = {}, 0
    for tag, length, body in _chunks(stream, size, "<"):
        if tag == b"fmt " and length >= 16:
            per_second = struct.unpack("<I", body[8:12])[0]  # bytes
        elif tag == b"data" and per_second:
            out["seconds"] = length / per_second
        elif tag == b"acid" and length >= 24:
            flags, root, _, _, beats, _, _, bpm = struct.unpack("<IHHfIHHf", body[:24])
            if flags & 1:
                out["kind"] = "one_shot"
            elif beats:
                out["kind"] = "loop"
                if 40 <= bpm <= 300:
                    out["bpm"] = round(bpm, 2)
            if flags & 2:
                out["key"] = (root % 12, None)
    return out


def _aiff(stream, size) -> dict:
    out, beats = {}, 0
    for tag, length, body in _chunks(stream, size, ">"):
        if tag == b"COMM" and length >= 18:
            exponent, mantissa = struct.unpack(">HQ", body[8:18])  # 80-bit float
            rate = mantissa * 2.0 ** ((exponent & 0x7FFF) - 16383 - 63)
            if rate > 0:
                out["seconds"] = struct.unpack(">I", body[2:6])[0] / rate
        elif tag == b"basc" and length >= 18:
            _, beats, root, scale, _, _, shape = struct.unpack(">IIHHHHH", body[:18])
            out["kind"] = "one_shot" if shape == 1 else "loop"
            if scale in (1, 2):
                out["key"] = (root % 12, "minor" if scale == 1 else "major")
    if out.get("kind") == "loop" and beats and out.get("seconds"):
        bpm = beats * 60 / out["seconds"]
        if 40 <= bpm <= 300:
            out["bpm"] = round(bpm, 2)
    return out


def read_header(sample: Sample) -> dict:
    """Length, kind, tempo and key a file states about itself; empty when it states nothing."""
    try:
        stream, info = open_confined(sample.path, [sample.root])
        with stream:
            head = stream.read(42)
            if head[:4] in (b"RIFF", b"RF64") and head[8:12] == b"WAVE":
                return _wav(stream, info.st_size)
            if head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
                return _aiff(stream, info.st_size)
            if head[:4] == b"fLaC" and len(head) == 42:
                packed = int.from_bytes(head[18:26], "big")
                rate, frames = packed >> 44, packed & 0xFFFFFFFFF
                return {"seconds": frames / rate} if rate and frames else {}
    except (OSError, ValueError, struct.error, OverflowError):  # unreadable or malformed
        pass
    return {}


def _listing(roots, refresh) -> tuple[list, bool, float]:
    """(samples, complete, time). A rescan keeps what was already read from unchanged files."""
    key, now = tuple(map(str, roots)), time.monotonic()
    old = _cache.get(key)
    if old and not refresh and now - old[2] < LIFETIME:
        return old
    known = {(s.path, s.size, s.added): s for s in old[0]} if old else {}
    found, seen, complete = [], set(), True
    for root in roots:
        stack = [root]
        while stack and complete:
            folder = stack.pop()
            try:
                entries = list(plain_entries(folder))
            except OSError:
                continue
            place = " / ".join((root.name, *Path(folder).relative_to(root).parts))
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                        continue
                    stem, suffix = os.path.splitext(entry.name)
                    if suffix.lower() not in SUFFIXES or stem.startswith("._"):
                        continue
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if entry.path in seen:  # nested roots
                    continue
                if len(found) >= MAX_FILES:
                    complete = False
                    break
                seen.add(entry.path)
                # A copied file keeps its old change time; its creation time says when it arrived.
                added = max(info.st_mtime, info.st_ctime)
                sample = known.get((entry.path, info.st_size, added))
                if sample is None:
                    sample = Sample(entry.path, entry.name, place, info.st_size, added, root)
                    sample.bpm, sample.key, sample.kind = parse_name(stem, place)
                found.append(sample)
    _cache.clear()
    _cache[key] = (found, complete, now)
    return _cache[key]


def _fact(sample, name):
    """What the name says, else what an already read header says."""
    header = sample.header or {}
    value = getattr(sample, name, None)
    if value is None:
        value = header.get(name)
    if value is None and name == "kind" and header.get("seconds", 9) < 1.5:
        return "one_shot"
    return value


def _hash(sample, limit):
    """Digest of the first ``limit`` bytes (None: the whole file)."""
    if limit not in sample.hashes:
        digest, left = hashlib.blake2b(digest_size=16), limit
        try:
            stream, _ = open_confined(sample.path, [sample.root])
            with stream:
                while left is None or left > 0:
                    data = stream.read(1 << 20 if left is None else left)
                    if not data:
                        break
                    digest.update(data)
                    left = None if left is None else left - len(data)
        except (OSError, ValueError):
            return None
        sample.hashes[limit] = digest.digest()
    return sample.hashes[limit]


def _duplicates(samples) -> tuple[list, bool]:
    """(groups of byte-identical files, finished in time), most wasted space first."""
    sizes: dict = {}
    for s in samples:
        if s.size:
            sizes.setdefault(s.size, []).append(s)

    def waste(group):
        return -group[0].size * (len(group) - 1)

    stop = time.monotonic() + HASH_SECONDS
    found = []
    for same_size in sorted((g for g in sizes.values() if len(g) > 1), key=waste):
        groups = [same_size]
        for limit in (65536, None):  # most different files already differ at the start
            parts = []
            for group in groups:
                split: dict = {}
                for s in group:
                    if time.monotonic() > stop:
                        return sorted(found, key=waste), False
                    digest = _hash(s, limit)
                    if digest is not None:
                        split.setdefault(digest, []).append(s)
                parts += [g for g in split.values() if len(g) > 1]
            groups = parts
        found += groups
    return sorted(found, key=waste), True


def _row(s: Sample) -> dict:
    seconds = _fact(s, "seconds")
    return {
        "file": s.path,
        "seconds": None if seconds is None else round(seconds, 3),
        "kind": _fact(s, "kind"),
        "bpm": _fact(s, "bpm"),
        "key": key_name(_fact(s, "key")),
        "added": datetime.fromtimestamp(s.added).isoformat(timespec="seconds"),
    }


class _Filter:
    """Applies the filters, reading a header only when the name leaves a question open."""

    def __init__(self, kind, key, spans):
        self.kind, self.key, self.spans = kind, key, spans
        self.stop = time.monotonic() + HEADER_SECONDS
        self.unread = 0

    def _known(self, s, name):
        value = _fact(s, name)
        if value is None and s.header is None:
            if time.monotonic() > self.stop:
                self.unread += 1
                return None
            s.header = read_header(s)
            value = _fact(s, name)
        return value

    def __call__(self, s) -> bool:
        if self.kind is not None and self._known(s, "kind") != self.kind:
            return False
        for name, span in self.spans.items():
            if span is not None:
                value = self._known(s, name)
                if value is None or not span[0] <= value <= span[1]:
                    return False
        if self.key is not None:
            value = self._known(s, "key")
            if value is None or value[0] != self.key[0]:
                return False
            return None in (value[1], self.key[1]) or value[1] == self.key[1]
        return True


def find(
    roots, query="", *, kind=None, seconds=None, bpm=None, key=None, newest=False,
    duplicates=False, limit=25, offset=0, refresh=False,
) -> dict:  # fmt: skip
    spans = {"bpm": bpm, "seconds": seconds}
    for name, span in spans.items():
        if span is not None and span[0] > span[1]:
            raise Invalid(f"{name} must be [lowest, highest]")
    wanted = None if key is None else parse_key(key)
    roots = [r for r in roots if r.is_dir()]
    if not roots:
        raise Invalid("no folder in ABLETONLIVEMCP_SAMPLE_ROOTS exists")
    words = query.lower().split()
    with _lock:
        samples, listed, _ = _listing(roots, refresh)
        hits = []
        for s in samples:
            name, place = s.name.lower(), s.place.lower()
            if all(w in name or w in place for w in words):
                # words in the file name rank above words in its folders
                order = -s.added if newest else -sum(w in name for w in words)
                hits.append((order, name, s.path, s))
        hits.sort(key=lambda h: h[:3])
        fits = _Filter(kind, wanted, spans)
        kept = [h[3] for h in hits if fits(h[3])]
        complete = listed and not fits.unread
        reply = {"searched": len(samples), "matches": len(kept)}
        if duplicates:
            groups, finished = _duplicates(kept)
            complete = complete and finished
            reply["duplicate_groups"] = len(groups)
            reply["duplicates"] = [
                {"bytes": g[0].size, "count": len(g), "files": [s.path for s in g[:10]]}
                for g in groups[offset : offset + limit]
            ]
        else:
            page = kept[offset : offset + limit]
            for s in page:
                if s.header is None:
                    s.header = read_header(s)
            reply["samples"] = [_row(s) for s in page]
    reply["complete"] = complete
    if not listed:
        reply["note"] = f"only the first {MAX_FILES} files were listed; use narrower roots"
    elif not complete:
        reply["note"] = "time budget reached; repeat the call to continue where it stopped"
    return reply
