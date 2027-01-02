# Local permissions and visibility

AbletonLiveMCP uses stdio and a mutually authenticated loopback bridge. These are local
capabilities, not OAuth scopes. Tool visibility does not grant authority.

New private bridge configurations contain:

```json
{
  "read_only": true,
  "permissions": ["transport", "edit"]
}
```

Keep the installer's existing secret and other configuration fields. Setting `read_only`
to false enables only the listed capabilities:

| Permission | Allows |
| --- | --- |
| `transport` | Playback, range metering, section analysis, launches, selection, and view changes |
| `edit` | Track/clip/device edits, recording, chain builds, and undo/redo |
| `files` | MIDI export and new Vital and Serum preset copies. MIDI import also requires `edit` |
| `delete` | Deletion. A person confirms it in a form, except for unchanged objects the server made (see below) |

`live_revert_arrangement_clips` needs `edit` and fresh confirmation. Removing created
clips also requires `delete`. Unknown receipt kinds require both permissions.
The optional `live_check_confirmation` probe checks for an explicit boolean true. It works
in read-only mode, makes no changes and grants no permission for later calls.

Host audio analysis requires the monitoring toolset and explicit audio roots, a selected
input or an enabled Max tap. Read-only mode allows measurements of existing playback.
`live_analyze_section` starts playback, so requires transport permission. While Stream is on,
the tap sends data over unauthenticated UDP on 127.0.0.1:17943. By default this includes
stereo samples during playback and up to 100 ms of buffered sound from before playback.
Enable Metrics Only before Stream to send measurements and timing without audio samples.
Other local programs can receive or spoof this traffic. Turn Stream off after use.

MIDI file roots grant no audio or preset access. Vital reads and copies are confined to
`ABLETONLIVEMCP_VITAL_ROOTS`, Serum files to `ABLETONLIVEMCP_SERUM_ROOTS`. Mix planning is read-only. Applying a chain or creating
a seed-based group requires `edit`, including the group tool's preview.

`delete` covers `live_delete` and every call that deletes as part of another tool: cue deletes
in `live_set_cue_points` (`action: "delete"`), `live_create_clips(if_exists="replace")` and
`live_create_arrangement_clips` with `replace: true`. Those calls need `edit` and `delete`, and
the server asks the human to confirm them through the same form as `live_delete`; the same
tool's non-deleting calls need only `edit` and ask nothing.

Before asking, the server reads the objects the call would delete from Live and lists them
(names, cue times, clip spans). The write is bound to exactly those objects through bridge
references (`expect_clip` / `expect_replace` for replaces): if the Set changes while the form
is open, the call refuses (`stale_target`, `target_changed`) and nothing is deleted. An
acceptance that does not match a question shown for these same arguments refuses
`confirmation_stale`.

### Ask in the chat instead of a form

Some clients never show the form, so every delete fails. To approve deletes in the chat, add this
to your private `bridge.json` and start a new client session:

```json
"confirm_deletes": "chat"
```

The server then tells the assistant to name what goes and wait for your yes. Nothing enforces
that: an assistant that skips the question can delete. Save your Set first. The `delete` permission
is still required, and the call still refuses if the objects changed after it read them.
`live_check_confirmation` keeps showing the form. Any other value keeps the form on.

### What is deleted without asking

`live_delete` skips the form when every target is a MIDI clip or a track without devices that
this server created and nobody has changed since. When it creates such an object, the Remote
Script records its name, notes and settings. It compares them again in the same step that
deletes. One target that does not match brings the form back for the whole call. The `delete`
permission is still required.

These always ask: clips with envelopes, tracks with devices or automation, audio clips,
scenes, return tracks, duplicates, cue deletes, `replace` and receipt reverts. The record lives
in memory only. Opening another Set or restarting Live empties it, and then everything asks.
One limit: Live does not show scripts MPE expression, so expression drawn into notes the
server wrote does not count as a change.

The Remote Script decides whether a bridge call deletes from strictly typed arguments: a
`replace` that is not a JSON boolean is refused before any permission decision, so a string
like `"true"` cannot delete with only `edit`.

An empty permissions list permits no writes. Unknown names or a malformed list grant no
capabilities. The host and Live bridge independently enforce their respective operations;
the read-only switch always takes precedence. Existing configurations without a permissions
field retain their previous behavior. Add an explicit list to narrow them. The server never
edits the configuration to grant itself more access.

For a smaller read-only tool listing, set `ABLETONLIVEMCP_READ_ONLY_TOOLS=1` in the MCP client's
server environment. This removes mutation tools from discovery. Continue to use `read_only`
and permissions for enforcement, including against direct bridge clients.

MIDI import/export additionally require `ABLETONLIVEMCP_FILE_ROOTS`: absolute folders separated
by the platform path separator (`;` on Windows, `:` on Linux/macOS). No home or temporary
directory is granted by default. Existing files are never overwritten by export.

Authorization denials are logged to stderr using tool identifiers and required permissions,
without arguments, object names, file contents, or secrets. Set `ABLETONLIVEMCP_AUDIT=1` in the
MCP server environment to also log every allowed write in the same form. A denial says `permission_denied`
and `(not applied)`. Read state after an unknown write outcome; never retry it blindly.

Tool annotations guide clients; they are not authorization checks. Destructive confirmation
is a separate safeguard and cannot substitute for the `delete` permission.
