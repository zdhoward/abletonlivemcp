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

A default install enables 41 tools: `core` (32), `automation` (3) and `arrangement` (6).
Those toolsets stay enabled. To add others, set `ABLETONLIVEMCP_TOOLSETS` in the MCP
server's environment. Add this field alongside `command` and `args` in your client config:

```json
"env": {"ABLETONLIVEMCP_TOOLSETS": "core,drums,racks"}
```

Other opt-ins are `organize`, `als`, `library`, `recording`, `editing`, `song`, `view`,
`devices-advanced`, `monitoring`, `workflows`, `synth`, `files`, `compose`, `snapshots` and
`experimental`. `all` selects every toolset except `experimental` (80 tools). Use
`all,experimental` for everything.
You can instead add `"toolsets": "drums,racks"` to your existing private bridge config.
The environment takes precedence. Both are read when the server starts; open a new
client session so the client refreshes its tool list. Unknown toolset names stop startup.

`live_hello` reports enabled toolsets and the actions that refuse, with the reason. Add
`detail=true` for every capability and its evidence. Capabilities vary by object and Live
version. A tool's presence does not mean every action is supported. See
[known limits](validation.md#known-limits).

## Translate mixing terms

Call `live_hello(term="mix bus")` for the native Live object and suggested checks.
Read `docs://engineering` for the complete offline glossary. Neither lookup changes the Set.

For example, to put all drums through one compressor, first inspect group membership,
routing and diagnostics. Reuse the drum Group Track if it carries the intended tracks.
To regroup existing tracks, select them in Live and choose **Group Tracks**. Refresh
indices and check for outputs bypassing the group before loading the compressor.

Use a Return Track for a shared reverb send. For processing the final stereo output,
inspect Main. Live's **Drum Buss** device is an effect, separate from the drum group.

### Create a new submix

In a template, group one empty track and name the group **Seed**. Keep the group at the
top level, routed to Main, with its child routed to the group. Leave both free of devices,
clips, active sends, automation, mute, solo and arm. Read the current index with
`live_get_tracks`. For example, if Seed is at index 2, preview with `live_create_group`:

```json
{"seed_track":2,"expect_name":"Seed","name":"Drums","dry_run":true,
 "members":[{"kind":"midi","name":"Kick"},{"kind":"audio","name":"Room"}]}
```

Review inherited mixer values and insertion indices. Set `dry_run` to false to duplicate the
seed and insert the new tracks ahead of its copied placeholder. The original seed and the
empty placeholder remain. The copy gets a unique name such as `Drums Placeholder`.
Live can take a moment to report new outputs. If the first read shows missing routes,
`followup` records the subsequent checks. A completed creation can list empty MIDI tracks
in `awaiting_instrument`. They have no audio output yet. Load an instrument and verify
their routes with `live_get_tracks`. On a partial result, inspect `created` and `problems`
before further edits. Repeating the creation could add another group.

With `workflows` enabled, use `live_plan_mix(task="drum bus", members=[4,5])` to check an
existing group. For a group at index 3, try `live_plan_mix(task="glue compression", track=3,
expect_name="Drums", settings={"threshold_db":-12,"ratio":2})`. Review warnings, then pass
the returned plan ID to `live_build_chain`. Replan after membership or routing changes.
Group plans also accept audio effect racks. Group placement needs verification in Live.
Other tasks include low cut and high cut with `frequency_hz`, and gain trim with `gain_db`.
Use `append=true` only when the new processor belongs after existing devices.

### Edit a Vital sound

Enable `synth` and set `ABLETONLIVEMCP_VITAL_ROOTS` to absolute preset folders separated by
the system path separator. Pass an absolute `.vital` file to `live_get_vital_preset`, optionally
with `sections=["env_1","filter_1"]`. Use the reported units and ranges as the edit contract.
`live_write_vital_preset` takes the original `source`, a new absolute `file`, and `changes`
such as `{"env_1_attack":0.01,"filter_1_cutoff":880}`. It verifies a new copy on disk.
Load that copy in Vital to audition it. Versions before 0.9 are read-only and layouts newer
than 1.0 are refused.

### Edit a Serum 2 sound

Enable `synth` and set `ABLETONLIVEMCP_SERUM_ROOTS` to absolute preset folders. Find a preset with
`live_find_serum_presets(query="wobble bass")`, then read it with `live_get_serum_preset`. Pass
`compare_to` to see what differs between two presets, or `sections` for every stored value.
`live_write_serum_preset` writes an edited copy to a new file and never overwrites one. Ranges are
not checked, so stay near values other presets use, then load the copy in Serum and listen.
Serum 1 `.fxp` files can be found but not read.

## Measure and compare a section

### Max for Live tap

Install the audio extra, enable `monitoring`, set `ABLETONLIVEMCP_MAX_TAP=1` in the host
environment and restart the MCP client. Build the device once in a User Library folder with
`python -m abletonlivemcp.max_device "<folder>"`. Keep both generated files together.
Place **MCP Tap** at the desired point on a track, group or Main. Enable **Stream** on
exactly one instance and turn it off afterward. For beat zero, enable Stream a second
before measuring. Rebuild and reload older copies to pick up the startup buffer and
queue changes. Playback sends stereo audio locally, including up to 100 ms of preroll.
See [permissions](permissions.md) for privacy and access details.

- During playback use `live_analyze_audio(seconds=4, max_tap=true)` for an immediate window.
- For levels and frequency bands without transmitting audio samples, turn on **Metrics Only**
  before enabling **Stream**, then call
  `live_analyze_audio(seconds=4, max_tap=true, metrics_only=true)`. Max computes these
  measurements locally. This mode has no snapshot or reference comparison. Turn Stream off
  before switching back to audio for section comparisons.
- For synchronized A/B, stop playback and call `live_analyze_section(start=32, end=48)`.
  Use zero-based beats at constant tempo and 0.5–29.75 seconds. Allow 100 ms on either side
  for playback. Repeat with the same tap and `reference` set to the first snapshot ID.
  Timing comes from Max's host beat clock. The receiver rejects packet loss, clock drift
  above 35 ms, mismatched references and incomplete coverage. It does not verify the tap's
  track or compensate for plugin latency. Tested with Live 12.4.17 at 48 kHz and 136 BPM.

### Meters, loopback and existing audio

With playback stopped, call `live_meter_range(start=32, end=48, tracks=[2, 4])` using
zero-based beats. This starts audible playback. One call takes up to 15 tracks plus Main,
which is always included, and up to 30 seconds. In beats that is half the tempo, such as
60 beats at 120 BPM. Poll `live_get_operation` and use the measurement only when ready.
Check the reported coverage and restoration.

To compare parts of a song, pass `sections=[[32, 48], [96, 112]]` instead of `start` and `end`:
up to 24 ranges and 120 seconds in all, played one after another. Each track returns its peak
and mean. Add `timeline=true` for the levels over time. Tracks without audio output are listed
under `skipped` in the first reply.

`peak_db_approx` and `mean_db_approx` convert Live's 0 to 1 meter position with
`76 x position - 70`, measured with a sine on Live 12.4.17 from -60 to 0 dBFS. Meters are
sampled about ten times per second. Steady sound reads within about 0.1 dB, but short hits can
be missed and read several dB low. A section can also start with the tail of the one before it.
Use `live_analyze_section` when you need exact levels.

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

For a preset reload test, put the tap immediately after the instrument and play the same
isolated MIDI phrase twice with `live_analyze_section`, once before and once after reloading.
Check `dominant_peak_shift_semitones` for shifts near an octave. A stronger harmonic can
also move the peak. Compare `matched_envelope_mae_db` (mean absolute difference between
50 ms levels with a -100 dB floor), matched band deltas and gain. These measure the audio
at the tap. They cannot identify the patch or verify the MIDI input.

### Compare and check audio files

With `ABLETONLIVEMCP_AUDIO_ROOTS` set, `live_compare_audio` measures a file against a reference
after matching loudness: frequency bands, stereo width, dynamics and timing offset.
`live_check_audio` looks for clipping, silence, phase and tonal problems in one file, or for
stems that compete for the same frequencies when given several.

### Bounce to WAV

Live has no export command for scripts. `live_bounce(start=32, end=64, tracks=["master", 2])`
in `recording` plays the range once in real time into temporary tracks and removes them again.
Poll it with `operation`. Stop playback and disarm every track first. One call covers up to 10
minutes. For a final master, use Live's own export.

### Find samples

Enable `library` and set `ABLETONLIVEMCP_SAMPLE_ROOTS`. `live_find_samples` searches by words,
kind, tempo, key and length. Tempo and key come from file names and headers, not from listening.

## Write and check notes

The `compose` toolset works on MIDI. `live_compose_notes` returns chords, arpeggios, basslines,
melodies, drum patterns or Euclidean rhythms as rows for `live_create_clips` or `live_edit_notes`.
It writes nothing, and the same `seed` gives the same result. `live_transform_notes` changes an
existing clip. It only previews until you pass `preview=false`. `live_analyze_harmony` estimates
the key and chords of up to 16 clips and lists notes that clash between tracks.

## Keep a sound to return to

`live_snapshot(action="save", name="mix 1")` in `snapshots` stores every track's mixer and device
parameters in a file outside the Set. `compare` lists what changed since, and
`live_recall_snapshot` writes the old values back. Clips, routing and settings a plug-in does not
expose are not included.

## Reach the rest of Live

`live_get_object` and `live_edit_object` in `experimental` read and change any object Live offers
to scripts, such as take lanes or a clip's scale. Start with `describe=true` to list an object's
properties and functions. Nothing checks what a function does, so use a dedicated tool where
there is one.

## Assign a clip groove

Read `live_get_session(include=["groove"])` for the first 64 Groove Pool entries and
`groove_amount` (1.0 means 100%). Use the current
zero-based index and exact entry name. For example, with a separate hats clip and
a matching entry in the Set, pass these arguments to `live_set_clips`.

```json
{"targets":[{"clip":{"track":2,"arrangement":0},"expect_name":"Hats",
             "groove":{"index":0,"expect_name":"Swing 16ths 54"}}]}
```

Use `scene` instead of `arrangement` for Session clips. The same field works in
`live_edit_arrangement_clips`. Assignment affects the entire MIDI or already warped
audio clip. It leaves note positions, groove settings and global amount unchanged.
At zero global amount you won't hear the groove timing. Changing global amount or
pool parameters with `live_set_session` can affect other clips.

Check `live_get_clips(clips=[...], detail=True)` for `has_groove` and `groove` with
its index and name. A null index means the assignment could not be matched to a
listed entry. Reassign the previous entry to switch back. To clear a groove,
select **None** in Live. Live 12.2 rejected clearing via the API. Groove assignment
is separate from reversible MIDI edits and changing a groove invalidates earlier
receipts for that clip. Use Live to load or extract new grooves.

## Keep edits recoverable

For existing Arrangement MIDI clips, pass `reversible=true` to `live_edit_notes` or
`live_edit_arrangement_clips`. Use `live_revert_arrangement_clips` with the returned
`rollback.receipt` to restore the edit. Revert newest first. Restoring removed notes
assigns new IDs and cannot restore MPE expression. Older receipts may then refuse.
Loop, marker, groove, take-lane, audio and Session edits do not support this mode.

For exposed parameter writes, pass the returned `rollback.receipt` as `restore` to
`live_set_device_parameters` with the original track and path, omitting `settings`.
The host keeps 64 receipts in memory. Expired references, changed values or automation
block the restore. Only recorded values are covered. Preset changes, hidden settings
and automation are outside this recovery path.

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
| `ABLETONLIVEMCP_DATA_DIR` | Directory for global labels and sound snapshots |
| `ABLETONLIVEMCP_SAMPLE_ROOTS` | Absolute folders searched by `live_find_samples` |
| `ABLETONLIVEMCP_SERUM_ROOTS` | Absolute folders for Serum presets |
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
Shape curves in Live.

Live gives scripts no envelope on an Arrangement clip. To automate a part that is already on
the timeline, such as a volume move in one section, call `live_record_automation`. It plays
the range once and records the moves as track automation. The clips stay as they are:

```json
{"start":32,"end":64,"targets":[{"track":7,"parameter":{"mixer":"volume"},"points":[{"time":32,"value":0.72}]}]}
```

For a repeating or curved move, give a `shape` instead of points, here a one-bar wobble:

```json
{"shape":{"kind":"sine","low":0.3,"high":0.8,"cycle":4}}
```

Kinds are `ramp` (with `bend`), `sine`, `triangle`, `saw_up`, `saw_down` and `square`.
`live_set_automation` takes the same shapes with a `start` and `end` in the clip.

Each point's value holds until the next one, or glides there with `"ramp": true`. At `end` the
parameter returns to what it was. Stop playback and disarm every track first. One call covers
up to 30 seconds, and a step can land up to about 0.1 seconds early. Afterwards, move the
playhead into the range and read the parameter to check it.

Some controllers arm the selected track by themselves, and Live would then record a clip over
the part. The call selects Main while it records and gives the selection back at the end. Leave
the tracks alone until it finishes: a track that becomes armed ends the take.

`live_edit_arrangement_clips` moves (`move_to`, `to_track`), resizes (`end_at`) or splits
(`split_at`) clips. `live_copy_arrangement` copies a range on several tracks, for example to repeat
a chorus. The destination must be free. Track automation is not moved or copied with the clips.

From a source checkout with the package installed, run the
[filter sweep example](../examples/filter_sweep_buildup.py):

```sh
python examples/filter_sweep_buildup.py
```

It adds a MIDI track with an Auto Filter and a 16-beat Session high-pass sweep. It
leaves existing tracks alone and never saves the Set. Writes must be enabled.
Use `--length` to change the sweep or `--play` to launch it.
