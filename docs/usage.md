# Toolsets and usage

## Write safety

Save a copy of the Set in Live before editing. Most writes are one Live undo step
(`live_undo`). `live_set_labels`, `live_build_chain`, a `live_delete` or
`live_duplicate` mixing kinds (tracks with scenes, clips or devices: one bridge call per
kind) and `live_set_cue_points` (it runs as an operation) can take several undo steps;
their replies make no `undo_steps` claim. A batch has no rollback.

Read state after an `unknown` outcome before writing again. For asynchronous operations,
poll `live_get_operation` only while `pending`; `ready`, `failed` and `unknown` are final.
The server cannot save or open a Set through Live's API. Save your work in Live.
Set-label persistence after save/reopen remains experimental.

## Toolsets

A default install enables 38 tools: `core` (31), `automation` (2) and `arrangement` (5).
Those toolsets stay enabled. To add others, set `ABLETONLIVEMCP_TOOLSETS` in the MCP
server's environment. Add this field alongside `command` and `args` in your client config:

```json
"env": {"ABLETONLIVEMCP_TOOLSETS": "core,drums,racks"}
```

Other opt-ins are `organize`, `als`, `library`, `recording`, `editing`, `song`, `view`,
`devices-advanced`, `monitoring` and `files`. `all` selects every non-experimental toolset (61 tools).
You can instead add `"toolsets": "drums,racks"` to your existing private bridge config.
The environment takes precedence. Both are read when the server starts; open a new
client session so the client refreshes its tool list. Unknown toolset names stop startup.

`live_hello` reports enabled toolsets and capabilities. Capabilities vary by object and
Live version. A tool's presence does not mean every action is supported. See
[known limits](validation.md#known-limits).

## Translate mixing terms

Call `live_hello(term="mix bus")` for the native Live object and suggested checks.
Read `docs://engineering` for the complete offline glossary. Neither lookup changes the Set.

For example, to put all drums through one compressor, first inspect group membership,
routing and diagnostics. Reuse the drum Group Track if it carries the intended tracks.
If a new group is needed, select those tracks in Live and choose **Group Tracks**.
The MCP can inspect groups and process them, but cannot create them. Refresh track
indices and check for outputs bypassing the group before loading the compressor.

Use a Return Track for a shared reverb send. For processing the final stereo output,
inspect Main. Live's **Drum Buss** device is an effect, separate from the drum group.

## Measure and compare a section

With playback stopped, call `live_meter_range(start=32, end=48, tracks=[2, 4])` using
zero-based beats. This starts audible playback. Poll `live_get_operation` and use the
measurement only when ready. Check the reported coverage and restoration. Meter positions
are sampled about ten times per second and can miss transients.

For waveform measurements, install the audio extra with `pip install -e ".[audio]"` from
this checkout and enable `monitoring`. Choose either source in the MCP server environment.

- Set `ABLETONLIVEMCP_AUDIO_INPUT` to the exact, unique PortAudio name of a dedicated stereo
  loopback. Route the intended track, bus or Main to channels 1 and 2. Calling
  `live_analyze_audio(seconds=4)` captures those channels immediately. There is no default
  input. This cannot establish what Live routed there or identify the playing bars.
- Set `ABLETONLIVEMCP_AUDIO_ROOTS` to absolute folders separated by the system path separator.
  Pass an absolute WAV or FLAC `file` and optional `start_seconds` to analyze existing audio.

Use the same phrase, octave, tap and duration (0.5–30 seconds) for both passes. Pass the first
`snapshot` as `reference` on the second call. Positive matched band deltas mean more energy
in the second pass after matching integrated loudness. Check the 50 ms envelope, correlation,
mono loss and four-times oversampled peak estimate separately. Null levels indicate silence
or unavailable measurements. No samples are written or returned. The server retains up to
32 metric snapshots for comparison for 30 minutes, cleared on restart.

## Keep edits recoverable

Use `live_create_arrangement_clips(reversible=True, ...)` for new MIDI clips without
replacement. Keep `rollback.receipt`. Calling `live_revert_arrangement_clips` previews those
clips for confirmation and rechecks their identity, notes and exposed properties before
deleting. A changed clip blocks the batch. Check partial results for any remaining clips.
Only the last 16 receipts for the open Set are available. Live does not expose every envelope
edit. Use `live_get_tracks(include=["diagnostics"])` to inspect consumers and silent outputs.
Track deletion prompts include routing warnings. Plugin sidechains are outside that scan.

Use `live_get_device_extras` in `devices-advanced` before a preset reload. Pass its
`fingerprint` as `compare_to` afterward. If only Device On is visible, the patch cannot be
verified from those controls. Compare the same MIDI phrase using the audio steps above.
If a load reports `landed_outside_target`, inspect the expected and observed paths before
retrying. To test a client's form support safely, call `live_check_confirmation`.

Tools name a track by 0-based index, `"return:N"` (return track N) or `"master"`.

## Optional settings

Set these in the MCP server's environment when needed:

| Variable | Purpose |
| --- | --- |
| `ABLETONLIVEMCP_READ_ONLY_TOOLS=1` | List only read tools; private bridge policy still enforces access |
| `ABLETONLIVEMCP_AUDIT=1` | Log allowed writes to stderr with tool/permission names, without arguments |
| `ABLETONLIVEMCP_FILE_ROOTS` | Absolute allowed folders for MIDI import/export |
| `ABLETONLIVEMCP_ALS_ROOTS` | Absolute allowed folders for offline project scans |
| `ABLETONLIVEMCP_DATA_DIR` | Directory for global label storage |
| `ABLETONLIVEMCP_KNOWLEDGE` | Your own Markdown reference directory for the `library` toolset |

Separate file and project roots with `;` on Windows or `:` on macOS/Linux. MIDI tools
have no allowed roots by default. Personal reference material is optional and stays
outside the public package. Tool visibility grants no write permission; see
[local permissions](permissions.md).

## Arrangement buildup example

Ask: "Turn Intro into an EDM buildup, with the drop on DROP." Read locators with
`live_get_arrangement`, create Session automation carriers with `live_create_clips` and
`live_set_automation`, then place them with `live_create_arrangement_clips`:

```json
{"clips":[{"track":7,"kind":"from_session","scene":0,"start":0}]}
```

Read actual track indices from your Set; the example uses track 7. Session automation
becomes track automation on the Arrangement. Call
`live_transport(action="back_to_arranger")` before playback.

Automation accepts `points: [{"time":0,"value":0},{"time":16,"value":1}]` (two or three
points, linear segments; requires `clear:true` and spans the whole clip) or `steps`.
Shape curves in Live. Direct timeline envelope reads/writes and arrangement clip
move/split/take-lane edits are unavailable.

From a source checkout with the package installed, run the
[filter sweep example](../examples/filter_sweep_buildup.py):

```sh
python examples/filter_sweep_buildup.py
```

It adds a MIDI track with an Auto Filter and a 16-beat Session high-pass sweep. It
leaves existing tracks alone and never saves the Set. Writes must be enabled.
Use `--length` to change the sweep or `--play` to launch it.
