"""Note names, scales and chords as plain numbers. Pure functions, no Live.

Octaves follow Live: C3 is MIDI note 60.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .errors import Invalid

SCALES: dict[str, tuple[int, ...]] = {
    "major": (0, 2, 4, 5, 7, 9, 11),
    "minor": (0, 2, 3, 5, 7, 8, 10),
    "dorian": (0, 2, 3, 5, 7, 9, 10),
    "phrygian": (0, 1, 3, 5, 7, 8, 10),
    "lydian": (0, 2, 4, 6, 7, 9, 11),
    "mixolydian": (0, 2, 4, 5, 7, 9, 10),
    "locrian": (0, 1, 3, 5, 6, 8, 10),
    "harmonic minor": (0, 2, 3, 5, 7, 8, 11),
    "melodic minor": (0, 2, 3, 5, 7, 9, 11),
    "phrygian dominant": (0, 1, 4, 5, 7, 8, 10),
    "major pentatonic": (0, 2, 4, 7, 9),
    "minor pentatonic": (0, 3, 5, 7, 10),
    "blues": (0, 3, 5, 6, 7, 10),
}
_SCALE_ALIASES = {"": "major", "maj": "major", "M": "major", "m": "minor", "min": "minor"}
_SCALE_ALIASES |= {"ionian": "major", "aeolian": "minor", "natural minor": "minor"}

# Chord suffix -> semitones above the root. The first spelling of a shape is the one reported.
QUALITIES: dict[str, tuple[int, ...]] = {
    "": (0, 4, 7), "m": (0, 3, 7), "5": (0, 7), "dim": (0, 3, 6), "aug": (0, 4, 8),
    "sus4": (0, 5, 7), "sus2": (0, 2, 7),
    "7": (0, 4, 7, 10), "maj7": (0, 4, 7, 11), "m7": (0, 3, 7, 10), "mMaj7": (0, 3, 7, 11),
    "m7b5": (0, 3, 6, 10), "dim7": (0, 3, 6, 9), "6": (0, 4, 7, 9), "m6": (0, 3, 7, 9),
    "7sus4": (0, 5, 7, 10), "7b5": (0, 4, 6, 10), "7#5": (0, 4, 8, 10),
    "7b9": (0, 4, 7, 10, 13), "7#9": (0, 4, 7, 10, 15), "7#11": (0, 4, 7, 10, 18),
    "maj7#11": (0, 4, 7, 11, 18),
    "add9": (0, 4, 7, 14), "madd9": (0, 3, 7, 14), "6/9": (0, 4, 7, 9, 14),
    "9": (0, 4, 7, 10, 14), "maj9": (0, 4, 7, 11, 14), "m9": (0, 3, 7, 10, 14),
    "9sus4": (0, 5, 7, 10, 14),
    "11": (0, 4, 7, 10, 14, 17), "m11": (0, 3, 7, 10, 14, 17),
    "13": (0, 4, 7, 10, 14, 21), "maj13": (0, 4, 7, 11, 14, 21), "m13": (0, 3, 7, 10, 14, 21),
}  # fmt: skip
_QUALITY_ALIASES = {
    "maj": "", "M": "", "min": "m", "-": "m", "o": "dim", "°": "dim", "+": "aug", "sus": "sus4",
    "M7": "maj7", "min7": "m7", "-7": "m7", "mM7": "mMaj7", "m(maj7)": "mMaj7", "mmaj7": "mMaj7",
    "ø": "m7b5", "ø7": "m7b5", "min7b5": "m7b5", "o7": "dim7", "°7": "dim7", "7sus": "7sus4",
    "aug7": "7#5", "+7": "7#5", "M9": "maj9", "min9": "m9", "min6": "m6", "69": "6/9",
    "min11": "m11", "min13": "m13", "M13": "maj13", "9sus": "9sus4",
}  # fmt: skip

_LETTERS = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
_ACCIDENTALS = {"": 0, "#": 1, "♯": 1, "b": -1, "♭": -1}
_SHARP = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
_FLAT = ("C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B")
_NOTE = re.compile(r"([A-G])([#b♯♭]?)")
_ROMAN = re.compile(r"([#b♯♭]?)(VII|VI|IV|V|III|II|I|vii|vi|iv|v|iii|ii|i)(.*)", re.S)
_DEGREES = {"I": 0, "II": 1, "III": 2, "IV": 3, "V": 4, "VI": 5, "VII": 6}


@dataclass(frozen=True)
class Key:
    tonic: int
    scale: str

    @property
    def classes(self) -> frozenset[int]:
        return frozenset((self.tonic + s) % 12 for s in SCALES[self.scale])

    @property
    def flats(self) -> bool:
        """Spell with flats when the nearest plain major or minor key does."""
        parent = self.tonic + (3 if 3 in SCALES[self.scale] else 0)
        return parent % 12 in (1, 3, 5, 8, 10)

    @property
    def name(self) -> str:
        return f"{class_name(self.tonic, self.flats)} {self.scale}"


@dataclass(frozen=True)
class Chord:
    name: str
    root: int
    tones: tuple[int, ...]
    bass: int | None = None  # pitch class after a slash

    @property
    def classes(self) -> frozenset[int]:
        return frozenset((self.root + t) % 12 for t in self.tones)


def class_name(pitch_class: int, flats: bool = False) -> str:
    return (_FLAT if flats else _SHARP)[pitch_class % 12]


def pitch_name(pitch: int, flats: bool = False) -> str:
    return f"{class_name(pitch, flats)}{pitch // 12 - 2}"


def note_class(text: str) -> int | None:
    match = _NOTE.fullmatch(text)
    return None if match is None else (_LETTERS[match[1]] + _ACCIDENTALS[match[2]]) % 12


def parse_key(text: str) -> Key:
    """``A minor``, ``F# dorian``, ``Bbm`` or ``C`` (major)."""
    clean = " ".join(text.replace("_", " ").split())
    match = _NOTE.match(clean[:1].upper() + clean[1:])
    if match:
        rest = clean[match.end() :].strip()
        scale = _SCALE_ALIASES.get(rest, rest.lower())
        scale = _SCALE_ALIASES.get(scale, scale)
        if scale in SCALES:
            return Key(note_class(match[0]), scale)
    raise Invalid(
        f"unknown key {text[:40]!r}: write a note and a scale, like 'F# minor'; "
        f"scales: {', '.join(SCALES)}"
    )


def _quality(text: str) -> tuple[int, ...] | None:
    return QUALITIES.get(_QUALITY_ALIASES.get(text, text))


def _bad_chord(token: str, why: str = "") -> Invalid:
    return Invalid(f"unknown chord {token[:40]!r}{why}; examples: Am7, F/A, Gsus4, bVI, V7")


def parse_chord(token: str, key: Key | None = None) -> Chord:
    """A chord symbol, or a roman numeral when ``key`` is given. Upper case numerals are major,
    lower case minor. A plain numeral is the key's own degree; with b or # it counts from the
    major scale, so bVI and VI are the same chord in a minor key."""
    text, bass = token.strip(), None
    head, slash, tail = text.rpartition("/")
    if slash and head and (bass := note_class(tail)) is not None:
        text = head
    match = _NOTE.match(text)
    if match:
        root, tones = note_class(match[0]), _quality(text[match.end() :])
    else:
        match = _ROMAN.fullmatch(text)
        if match is None:
            raise _bad_chord(token)
        if key is None:
            raise _bad_chord(token, " without a key: roman numerals need 'key'")
        accidental, numeral, rest = match.groups()
        degree = _DEGREES[numeral.upper()]
        scale = SCALES[key.scale]
        if accidental:
            scale = SCALES["major"]
        elif len(scale) != 7:
            scale = SCALES["minor" if 3 in scale else "major"]
        root = (key.tonic + scale[degree] + _ACCIDENTALS[accidental]) % 12
        tones = None
        if numeral.islower():
            tones = _quality("m" + rest)
        if tones is None:
            tones = _quality(rest)
    if tones is None:
        raise _bad_chord(token)
    return Chord(token.strip(), root, tones, bass)


def scale_step(pitch: int, degrees: int, key: Key) -> int:
    """Move a pitch by scale steps. A note outside the scale keeps its distance above the scale
    note below it."""
    scale = SCALES[key.scale]
    octave, within = divmod(pitch - key.tonic, 12)
    index = max(i for i, s in enumerate(scale) if s <= within)
    shift, target = divmod(index + degrees, len(scale))
    return key.tonic + 12 * (octave + shift) + scale[target] + within - scale[index]


def nearest_in(pitch: int, classes: frozenset[int]) -> int:
    """The closest pitch whose class is in ``classes``; a tie goes down."""
    for distance in range(12):
        for candidate in (pitch - distance, pitch + distance):
            if candidate % 12 in classes and 0 <= candidate <= 127:
                return candidate
    raise Invalid("the scale has no notes")
