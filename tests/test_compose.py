"""Toolset compose: generated notes, transforms and harmony, with exact results (no Live)."""

import pytest
from tests.test_batch3_tools import Bridge, call

from abletonlivemcp import compose as writer
from abletonlivemcp import harmony, server, theory
from abletonlivemcp import note_transforms as nt
from abletonlivemcp.tools import compose


@pytest.fixture
def bridge(monkeypatch):
    fake = Bridge()
    monkeypatch.setattr(server, "_bridge", fake)
    monkeypatch.setattr(server, "_writable", lambda *_args: None)
    return fake


def rows(kind, **kwargs):
    out = call(compose.live_compose_notes, kind=kind, **kwargs)
    return [(n["start_time"], n["pitch"], n["duration"], n["velocity"]) for n in out["notes"]]


def pitches(kind, **kwargs):
    return [r[1] for r in rows(kind, **kwargs)]


# ---- generating ---------------------------------------------------------------------------------


def test_chords_symbols_numerals_and_lengths():
    assert rows("chords", chords=["Am7:2", "F/A"]) == [
        (0, 69, 2, 100), (0, 72, 2, 100), (0, 76, 2, 100), (0, 79, 2, 100),
        (2, 57, 4, 100), (2, 65, 4, 100), (2, 69, 4, 100), (2, 72, 4, 100),
    ]  # fmt: skip
    assert pitches("chords", chords=["Gsus4"], inversion=1) == [72, 74, 79]
    numerals = call(compose.live_compose_notes, kind="chords", key="A minor", chords=["i", "bVI"])
    assert [n["pitch"] for n in numerals["notes"]] == [69, 72, 76, 65, 69, 72]
    assert numerals["length"] == 8 and numerals["note_count"] == 6
    for token, root, tones in (
        ("VI", 5, (0, 4, 7)), ("V7", 4, (0, 4, 7, 10)), ("ii°", 11, (0, 3, 6)),
        ("iv7", 2, (0, 3, 7, 10)),
    ):  # fmt: skip
        chord = theory.parse_chord(token, theory.parse_key("A minor"))
        assert (chord.root, chord.tones) == (root, tones), token


def test_chords_voice_leading_moves_to_the_nearest_inversion():
    assert pitches("chords", chords=["Am", "F"], voice_leading=True) == [69, 72, 76, 69, 72, 77]


def test_chords_follow_a_rhythm_with_holds_accents_and_chance():
    args = {"chords": ["C5"], "rhythm": "x-.X", "rate": 0.5, "beats_per_chord": 2}
    assert rows("chords", **args) == [
        (0, 60, 1, 100), (0, 67, 1, 100), (1.5, 60, 0.5, 120), (1.5, 67, 0.5, 120)
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("style", "expected"),
    [
        ("up", [60, 64, 67, 60]),
        ("down", [67, 64, 60, 67]),
        ("updown", [60, 64, 67, 64]),
        ("downup", [67, 64, 60, 64]),
        ("converge", [60, 67, 64, 60]),
    ],
)
def test_arp_styles(style, expected):
    got = rows("arp", chords=["C:1"], style=style, gate=0.5)
    assert got == [(i * 0.25, p, 0.125, 100) for i, p in enumerate(expected)]


def test_arp_octaves_and_seeded_random():
    up = pitches("arp", chords=["C:2"], octaves=2, rate=0.25)
    assert up == [60, 64, 67, 72, 76, 79, 60, 64]
    args = {"chords": ["C"], "style": "random"}
    first = pitches("arp", seed=3, **args)
    assert first == pitches("arp", seed=3, **args) != pitches("arp", seed=4, **args)
    assert all(a != b for a, b in zip(first, first[1:], strict=False))


def test_euclid_rows_loop_and_rotate():
    got = rows(
        "euclid",
        euclid=[
            {"pitch": "kick", "pulses": 3, "steps": 8},
            {"pitch": 42, "pulses": 1, "steps": 3, "rotate": 1},
        ],
        length=2,
    )
    assert [(t, p) for t, p, *_ in got] == [
        (0, 36), (0.25, 42), (0.75, 36), (1, 42), (1.5, 36), (1.75, 42)
    ]  # fmt: skip
    assert writer.euclid_steps(5, 8) == [0, 2, 4, 5, 7]


def test_drum_grid_accent_ghost_chance_and_repeat():
    out = call(
        compose.live_compose_notes, kind="drums", drums={"snare": "x.oX", "C1": "5..."}, repeat=2
    )
    hits = [(n["start_time"], n["pitch"], n["velocity"]) for n in out["notes"]]
    bar = [(0, 36, 100), (0, 38, 100), (0.5, 38, 50), (0.75, 38, 120)]
    assert hits == bar + [(t + 1, p, v) for t, p, v in bar]
    assert out["notes"][0]["probability"] == 0.5 and "probability" not in out["notes"][1]
    assert out["length"] == 2


@pytest.mark.parametrize(
    ("style", "expected"),
    [
        ("root", [(0, 45, 1), (1, 45, 1), (2, 43, 1), (3, 43, 1)]),
        ("octave", [(0, 45, 0.5), (0.5, 57, 0.5), (1, 45, 0.5), (1.5, 57, 0.5),
                    (2, 43, 0.5), (2.5, 55, 0.5), (3, 43, 0.5), (3.5, 55, 0.5)]),
        ("offbeat", [(0.5, 45, 0.5), (1.5, 45, 0.5), (2.5, 43, 0.5), (3.5, 43, 0.5)]),
        ("reese", [(0, 45, 2), (2, 43, 2)]),
    ],
)  # fmt: skip
def test_bassline_styles(style, expected):
    got = rows("bassline", chords=["Am:2", "G:2"], style=style)
    assert [(t, p, d) for t, p, d, _ in got] == expected


def test_rolling_bass_leaves_the_snare_free_and_reese_joins_equal_roots():
    got = [(t, p, d) for t, p, d, _ in rows("bassline", chords=["Am"], style="rolling")]
    assert got == [
        (0, 45, 0.5), (0.5, 45, 0.25), (0.75, 45, 0.25), (1.5, 45, 0.5), (2, 57, 0.25),
        (2.25, 45, 0.25), (2.75, 45, 0.25), (3.25, 52, 0.25), (3.5, 45, 0.5),
    ]  # fmt: skip
    assert rows("bassline", chords=["Am", "Am7"], style="reese") == [(0, 45, 8, 100)]


def test_melody_keeps_to_the_scale_and_puts_chord_tones_on_strong_beats():
    args = {"key": "A minor", "chords": ["Am", "F"], "density": 1, "seed": 1}
    got = rows("melody", **args)
    line = [69, 72, 74, 72, 76, 77, 79, 81, 77, 79, 76, 74, 72, 71, 69, 69]
    assert got == rows("melody", **args) and [p for _, p, *_ in got] == line
    assert {p % 12 for _, p, *_ in got} <= theory.parse_key("A minor").classes
    strong = [(t, p % 12) for t, p, *_ in got if t % 2 == 0]
    assert all(c in ({9, 0, 4} if t < 4 else {5, 9, 0}) for t, c in strong)
    # density 0: only beats 1 and 3; the last note is the tonic
    sparse = rows("melody", key="C major", density=0, length=8, contour="up", seed=1)
    assert sparse == [(0, 60, 2, 100), (2, 65, 2, 100), (4, 69, 2, 100), (6, 72, 2, 100)]


def test_text_form_lists_note_names():
    out = call(
        compose.live_compose_notes, kind="chords", chords=["C"], start=4, response_format="text"
    )
    assert out["lines"] == ["4: C3 E3 G3 | 4 beats | v100"] and "notes" not in out


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"kind": "chords", "chords": ["Am", "Hm7"]}, "unknown chord 'Hm7'"),
        ({"kind": "chords", "chords": ["Cxyz"]}, "unknown chord 'Cxyz'"),
        ({"kind": "chords", "chords": ["iv"]}, "'iv' without a key"),
        ({"kind": "chords", "chords": ["C:x"]}, "bad chord length in 'C:x'"),
        ({"kind": "chords", "chords": ["C"], "key": "H minor"}, "unknown key 'H minor'"),
        ({"kind": "chords", "chords": ["C"], "density": 1}, "does not use density"),
        ({"kind": "arp"}, "needs chords"),
        ({"kind": "drums", "drums": {"kick": "x?"}}, "unknown step '\\?'"),
        ({"kind": "drums", "drums": {"kick": "x", "36": "x"}}, "same pad"),
        ({"kind": "arp", "chords": ["C"] * 26}, "416 notes; one call returns at most 400"),
    ],
)
def test_bad_requests_name_the_problem(kwargs, message):
    with pytest.raises(server.ToolFailure, match=message):
        call(compose.live_compose_notes, **kwargs)


# ---- transforming -------------------------------------------------------------------------------


def note(i, pitch, start, duration=1.0, velocity=100.0):
    return {
        "note_id": i, "pitch": pitch, "start_time": start, "duration": duration,
        "velocity": velocity, "mute": False, "probability": 1.0, "velocity_deviation": 0.0,
        "release_velocity": 64.0,
    }  # fmt: skip


CHORD = [note(1, 60, 0.0), note(2, 64, 0.0), note(3, 67, 0.0)]
LINE = [note(1, 60, 0.0, 0.5, 80), note(2, 62, 1.0, 0.5, 90), note(3, 66, 3.0, 0.5, 70)]


@pytest.mark.parametrize(
    ("notes", "step", "fields", "expected"),
    [
        ([note(1, 60, 0.1), note(2, 60, 0.3)], {"op": "quantize", "amount": 0.5, "swing": 0.6},
         ("start_time",), [(0.05,), (0.3,)]),
        (CHORD, {"op": "strum", "timing": 0.1}, ("pitch", "start_time", "duration"),
         [(60, 0, 1), (64, 0.1, 0.9), (67, 0.2, 0.8)]),
        (CHORD, {"op": "strum", "timing": 0.1, "direction": "down"}, ("pitch", "start_time"),
         [(67, 0), (64, 0.1), (60, 0.2)]),
        ([note(1, 60, 0.0)], {"op": "ratchet", "times": 4, "decay": 0.5},
         ("start_time", "duration", "velocity"),
         [(0, 0.25, 100), (0.25, 0.25, 50), (0.5, 0.25, 25), (0.75, 0.25, 12.5)]),
        (LINE, {"op": "legato"}, ("duration",), [(1,), (2,), (0.5,)]),
        (LINE, {"op": "staccato", "amount": 0.2}, ("duration",), [(0.1,), (0.1,), (0.1,)]),
        (LINE, {"op": "velocity", "from_velocity": 30, "to_velocity": 120, "curve": 2},
         ("velocity",), [(30,), (40,), (120,)]),
        (LINE, {"op": "transpose", "semitones": -12}, ("pitch",), [(48,), (50,), (54,)]),
        (LINE, {"op": "transpose", "degrees": 2, "key": "C major"}, ("pitch",),
         [(64,), (65,), (70,)]),
        (LINE, {"op": "fit_scale", "key": "C major"}, ("pitch",), [(60,), (62,), (65,)]),
        (LINE, {"op": "invert"}, ("pitch",), [(66,), (64,), (60,)]),
        (LINE, {"op": "invert", "axis": 60}, ("pitch",), [(60,), (58,), (54,)]),
        (LINE, {"op": "reverse"}, ("pitch", "start_time"), [(66, 0), (62, 2), (60, 3)]),
        (LINE, {"op": "stretch", "factor": 2}, ("start_time", "duration"),
         [(0, 1), (2, 1), (6, 1)]),
        (LINE, {"op": "thin", "amount": 0.4}, ("pitch",), [(60,), (62,)]),
        (LINE, {"op": "chance", "amount": 0.3}, ("probability",), [(0.3,)] * 3),
    ],
)  # fmt: skip
def test_transform_steps(notes, step, fields, expected):
    got = [tuple(n[f] for f in fields) for n in nt.transform(notes, [step])]
    assert got == [pytest.approx(row) for row in expected]


def test_humanize_is_seeded_and_stays_in_its_range():
    step = {"op": "humanize", "timing": 0.05, "velocity": 10, "seed": 7}
    got = nt.transform(LINE, [step])
    assert got == nt.transform(LINE, [step]) != nt.transform(LINE, [{**step, "seed": 8}])
    for old, new in zip(LINE, got, strict=True):
        assert 0 <= new["start_time"] and abs(new["start_time"] - old["start_time"]) <= 0.05
        assert abs(new["velocity"] - old["velocity"]) <= 10 and new["pitch"] == old["pitch"]


CLIP = {"track": 0, "scene": 0}


def writes(bridge):
    return [(m, p) for m, p in bridge.calls if m not in ("ref_issue", "get_notes")]


def test_transform_previews_by_default_then_modifies_the_same_note_ids(bridge):
    bridge.replies["get_notes"] = {"notes": LINE, "total": 3, "cursor": None}
    steps = [{"op": "transpose", "degrees": 1, "key": "C major"}, {"op": "staccato"}]
    out = call(compose.live_transform_notes, clip=CLIP, steps=steps)
    assert writes(bridge) == []
    assert out["preview"] and out["can_apply"]
    assert out["changes"] == {"modified": 3, "added": 0, "removed": 0}
    assert out["samples"][0] == {
        "note_id": 1,
        "before": {"pitch": 60, "duration": 0.5},
        "after": {"pitch": 62, "duration": 0.25},
    }
    call(compose.live_transform_notes, clip=CLIP, steps=steps, preview=False)
    ((method, params),) = writes(bridge)
    assert method == "edit_notes" and "add" not in params and "remove_ids" not in params
    assert params["targets"] == [{"kind": "clip", "ref": "R0", "expect_name": None}]
    assert params["modify"] == [
        {"note_id": 1, "pitch": 62, "duration": 0.25},
        {"note_id": 2, "pitch": 64, "duration": 0.25},
        {"note_id": 3, "pitch": 68, "duration": 0.25},
    ]


def test_transform_adds_and_removes_only_where_the_count_changes(bridge):
    bridge.replies["get_notes"] = {"notes": LINE, "total": 3, "cursor": None}
    address = {"track": 0, "arrangement": 2}
    args = {"clip": address, "preview": False, "reversible": True}
    call(compose.live_transform_notes, steps=[{"op": "ratchet"}], **args)
    method, params = bridge.last()
    assert method == "edit_notes_reversible" and params["reversible"] is True
    assert [m["note_id"] for m in params["modify"]] == [1, 2, 3]
    assert [n["start_time"] for n in params["add"]] == [0.25, 1.25, 3.25]
    call(compose.live_transform_notes, steps=[{"op": "thin", "amount": 0.34}], **args)
    assert bridge.last()[1]["remove_ids"] == [3] and "modify" not in bridge.last()[1]


def test_transform_refusals_write_nothing(bridge):
    many = [note(i, 60, float(i)) for i in range(201)]
    bridge.replies["get_notes"] = {"notes": many, "total": 201, "cursor": None}
    args = {"clip": CLIP, "steps": [{"op": "chance", "amount": 0.5}]}
    out = call(compose.live_transform_notes, **args)
    assert not out["can_apply"] and "201 modified (limit 200)" in out["blocked"]
    for steps, window, message in (
        (args["steps"], {}, "201 modified"),
        ([{"op": "transpose", "semitones": 100}], {}, "outside 0..127"),
        ([{"op": "legato", "grid": 1}], {}, "legato does not use grid"),
        ([{"op": "stretch"}], {}, "stretch needs factor"),
        ([{"op": "quantize"}], {}, "change nothing"),
        (args["steps"], {"time_from": 500, "time_span": 4}, "no notes"),
    ):
        with pytest.raises(server.ToolFailure, match=message):
            call(compose.live_transform_notes, clip=CLIP, steps=steps, preview=False, **window)
    assert writes(bridge) == []


# ---- analysing ----------------------------------------------------------------------------------


def parts(track, *notes):
    return [{"track": track, "pitch": p, "start": s, "end": s + d} for p, s, d in notes]


def progression(*chords):
    return parts(
        1, *[(p, 4.0 * i, 4.0) for i, pitches in enumerate(chords) for p in pitches]
    )


def test_key_chords_and_outside_notes():
    notes = progression((57, 60, 64), (53, 57, 60), (48, 52, 55), (55, 59, 62), (57, 60, 64))
    notes += parts(2, (70, 1.0, 0.5))
    out = harmony.analyze(notes, 0.0, 20.0, 4.0)
    assert out["key"]["estimate"] in ("A minor", "C major")  # relative keys: a small margin
    assert 0 <= out["key"]["confidence"] < 0.5
    assert [r["chord"] for r in out["chords"]] == ["Am", "F", "C", "G", "Am"]
    assert out["outside_key"]["total"] == 1
    assert out["outside_key"]["rows"][0]["note"] == "A#3"
    named = harmony.analyze(notes, 0.0, 20.0, 4.0, theory.parse_key("F major"))
    assert named["key"]["used"] == "F major" and named["outside_key"]["rows"][0]["note"] == "B2"


@pytest.mark.parametrize(
    ("pitches", "name"),
    [((57, 60, 64, 67), "Am7"), ((57, 60, 65), "F/A"), ((55, 60, 62), "Gsus4"), ((60,), None)],
)
def test_chord_names(pitches, name):
    assert harmony.name_chord(parts(1, *[(p, 0.0, 4.0) for p in pitches])) == name


def test_clashes_and_shared_register_between_tracks():
    notes = parts(1, (40, 0.0, 4.0), (47, 4.0, 1.0)) + parts(2, (41, 1.0, 1.0), (53, 4.0, 1.0))
    notes += parts(1, (41, 2.0, 0.5))  # the same track is not a clash with itself
    out = harmony.clashes(notes, False)
    assert out["total"] == 2
    assert out["rows"][0] == {
        "interval": "semitone", "low": {"track": 1, "note": "E1"},
        "high": {"track": 2, "note": "F1"}, "count": 1, "beats": 1.0, "first": 1.0,
    }  # fmt: skip
    assert out["rows"][1]["interval"] == "tritone" and out["rows"][1]["first"] == 4.0
    shared = harmony.registers(notes, False)["shared"]
    assert shared == [{"tracks": [1, 2], "low": "F1", "high": "B1", "share": 0.33}]


def test_analyze_tool_repeats_loops_and_places_arrangement_clips(bridge):
    def clip_rows(params):
        out = []
        for address in params["clips"]:
            size = 8.0 if address["track"] == 0 else 4.0
            row = {**address, "name": "n", "looping": True, "loop": [0.0, size]}
            row["markers"] = [0.0, size]
            if "arrangement" in address:
                row.update(start=16.0, end=24.0)
            out.append(row)
        return {"clips": out, "truncated": False}

    def clip_notes(params):
        if params["track"] == 0:
            found = [note(1, 60, 0.0, 4.0), note(2, 64, 0.0, 4.0), note(3, 67, 4.0, 4.0)]
        else:
            found = [note(1, 61, 0.0, 1.0)]
        return {"notes": found, "total": len(found), "cursor": None}

    bridge.replies.update(get_clips=clip_rows, get_notes=clip_notes)
    for field, first in (("scene", 0.0), ("arrangement", 16.0)):
        clips = [{"track": 0, field: 0}, {"track": 1, field: 0}]
        reply = call(compose.live_analyze_harmony, clips=clips, key="C major")
        data = reply["data"]
        assert reply["provenance"] == "live_object_text_untrusted"
        assert data["range"] == [first, first + 8]
        # the 4-beat clip loops, so C#3 sounds twice: once against C3, once against G3
        assert data["outside_key"]["rows"] == [
            {"track": 1, "note": "C#3", "pitch": 61, "count": 2, "beats": 2, "first": first}
        ]
        assert [(r["interval"], r["first"]) for r in data["clashes"]["rows"]] == [
            ("semitone", first), ("tritone", first + 4)
        ]  # fmt: skip
    assert writes(bridge) == [(m, p) for m, p in bridge.calls if m in ("get_clips", "session_info")]
    with pytest.raises(server.ToolFailure, match="only Session clips or only Arrangement"):
        mixed = [{"track": 0, "scene": 0}, {"track": 1, "arrangement": 0}]
        call(compose.live_analyze_harmony, clips=mixed)
