"""Engineering vocabulary shared by the MCP handshake and offline reference."""

import re

SUBMIX = (
    "For a mix bus or submix combining several tracks, prefer a native Group Track. "
    "Inspect live_get_tracks(include=['groups','routing','diagnostics']) first. "
    "Reuse a matching group and check for group_bypass. This MCP cannot group tracks. "
    "If needed, select the tracks in Live and use Group Tracks, then refresh indices. "
    "Never substitute an audio track or change routing without agreement."
)

GUIDE = (
    SUBMIX
    + " For shared parallel effects use sends and a Return Track. For the final stereo "
    "output use Main (selector 'master'). See docs://engineering or live_hello(term=...)."
)

# Each entry lists interchangeable names, the native destination and a check before editing.
TERMS = (
    (
        "mix bus|mix buss|bus|buss|submix|subgroup|drum bus|drums bus|vocal bus|"
        "instrumental bus|bass bus|group track|vocal buss|vocal group|drum group|music bus",
        "Group Track",
        SUBMIX + " For the entire final stereo mix, check Main instead. "
        "Drum Buss is also the name of a Live effect.",
    ),
    (
        "master bus|master buss|stereo bus|2 bus|two bus|master track|main output|main|master",
        "Main",
        "Use track selector 'master' for the final output. Check existing processing "
        "with live_get_device_parameters. Preserve a dedicated premaster if present.",
    ),
    (
        "aux send|send|aux return|fx bus|effects bus|reverb bus|delay bus|shared reverb",
        "Return Track and mixer sends",
        "Inspect existing returns and send levels with live_get_tracks. Use live_set_mixer "
        "for sends. Preserve the dry path and check wet mix and return routing.",
    ),
    (
        "parallel compression|new york compression|parallel processing",
        "Return Track or parallel Audio Effect Rack chains",
        "Use a send for a shared parallel path or parallel chains for local blending. "
        "Check latency, polarity and dry gain before combining paths.",
    ),
    (
        "insert|insert effect|bus compression|glue compression|drum buss",
        "Audio effect in the target device chain",
        "Verify the track or group and rack path with live_get_device_parameters. "
        "Use live_load_item for an insert and check live_get_operation for placement. "
        "For a drum submix use a Group Track. Drum Buss names a specific effect.",
    ),
    (
        "sidechain|side chain|ducking|key input|external key",
        "Compressor sidechain input",
        "Inspect the compressor and its exposed controls. Verify the external source, "
        "tap and gain reduction. Enabling compression alone does not establish an external key.",
    ),
    (
        "low cut|high pass|hpf|high pass filter",
        "EQ Eight or Auto Filter high-pass",
        "Attenuate lows. Check filter type, slope and cutoff with live_get_device_parameters.",
    ),
    (
        "high cut|low pass|lpf|low pass filter",
        "EQ Eight or Auto Filter low-pass",
        "Attenuate highs. Check filter type, slope and cutoff with live_get_device_parameters.",
    ),
    (
        "trim|gain staging|input gain|pre fader gain",
        "Clip gain or Utility before the relevant processor",
        "Check the gain point. For input trim, inspect the clip or upstream Utility. "
        "The track fader controls the level after the device chain.",
    ),
    (
        "volume ride|fader ride|automation ride",
        "Mixer volume automation",
        "Inspect live_get_automation and existing envelopes first. Check write capability "
        "before using live_set_automation. A static fader change cannot perform a ride.",
    ),
)


def _key(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.casefold()))


def lookup(term: str) -> dict:
    """Exact aliases only. An unknown request must never suggest an unrelated edit."""
    key = re.sub(
        r"^(?:(?:make|create|set up|setup|add) )?(?:a |an |the )?", "", _key(term)
    )
    for aliases, target, guidance in TERMS:
        if key in aliases.split("|"):
            return {"target": target, "guidance": guidance}
    return {"target": None, "available": [a.split("|")[0] for a, _, _ in TERMS]}


def reference() -> str:
    rows = [
        f"## {target}\n{aliases.replace('|', ', ')}\n\n{guidance}"
        for aliases, target, guidance in TERMS
    ]
    return "# Audio engineering terms in Ableton Live\n\n" + "\n\n".join(rows)
