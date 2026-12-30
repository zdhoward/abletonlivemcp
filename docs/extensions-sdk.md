# Ableton Extensions SDK as an integration route

Checked 2026-12-29. The SDK is in public beta, so recheck before acting on this page.

## Decision

Keep the Remote Script bridge. Do not add an Extensions backend yet.

- Ableton offers Extensions only in the Live 12 Suite **beta**. Stable Live 12.4.17 is not a
  supported host.
- We found no way to create Group Tracks or read meters, the two gaps that would most justify a switch.
- It would lose features this server has, including transport, clip launching, routing and automation.
- Its one clear addition is rendering an audio track's signal before its effects.

## Compatibility

| Item | Finding | Evidence |
| --- | --- | --- |
| Live version | Suite beta, 12.4.5 or later. Not Standard, Intro or Lite | [Product FAQ][product] |
| Stable 12.4.17 (December 10, 2026) | Not supported. The number is above 12.4.5, but the stable notes never mention Extensions | [Stable notes][stable] |
| Latest beta | 12.4.25b4 (December 17, 2026), still fixing Extension Host connection problems | [Beta notes][beta] |
| Node.js | The FAQ asks for 24.16.0. The beta's own runtime moved to 24.22.1 in 12.4.25b1 (October 29, 2026) | [Product FAQ][product], [beta notes][beta] |
| SDK download | Through Ableton's beta program on Centercode. The package was not on public npm | [SDK page][sdk], registry lookup |

We also inspected an installed Windows Suite 12.4.17 without starting it. Its executable contains
Extension Host message names, such as `render_pre_fx_audio` and `import_into_project`, but we found
no Extension Host program in the installation. Those names do not make the stable build usable.

## Limits that matter here

"Official" means an Ableton page. "Third party" means another developer's report on a beta SDK,
which we have not reproduced.

| Need | Finding | Basis |
| --- | --- | --- |
| Create a Group Track | No method reported; two projects list it as missing. Existing groups can be read | Third party: [Ready Set][readyset], [ulm0][ulm0] |
| Meter a track, group or Main | Not exposed | Third party: [ulm0][ulm0] |
| Render audio | `renderPreFxAudio` keeps the original volume since 12.4.5b11 (August 12, 2026) | Official: [beta notes][beta] |
| Scope of that render | Audio tracks only, before the device chain. It cannot measure a processed track, group or Main | Third party: [ulm0][ulm0] |
| Transport, launching, routing, automation curves, browser | Not exposed | Third party: [ulm0][ulm0] |
| Plug-ins | Only built-in Live devices can be inserted | Third party: [ulm0][ulm0] |
| Undo | A transaction covers synchronous changes only, so a multi-step batch can take several undo steps | Third party: [ulm0][ulm0] |

## Permissions

Ableton describes Node.js as separate from Live, warns that Extensions can be malicious, and tells
users to [trust the source][product]. Betas since 12.4.5b4 ask for confirmation at installation.
We found no published list of permissions an Extension can request.

File access is unclear. The beta notes mention an `ERR_ACCESS_DENIED` failure on `tempDirectory`,
which suggests some restriction, while [one developer][arsenault] reports full file access. Assume
no sandbox protects the user, and use only the SDK's storage and temporary directories.

An Extension would not inherit this server's [permissions](permissions.md). It would need its own
authentication, read-only default, permission checks and delete confirmation.

## Architecture

Ableton documents Extensions as [right-click actions that run once and stop][product]. This server
needs a connection that stays available while Live is open. One project does
[host an MCP server inside an Extension][ulm0], so it appears possible, but Ableton's pages do not
describe that use and it could break between betas.

If the SDK becomes worthwhile, add it as an optional companion:

1. Keep the Python MCP server as the only client-facing endpoint.
2. Give the Extension a small authenticated loopback connection to it, starting with reads.
3. Offer only what the Remote Script lacks, such as pre-effects rendering.
4. Never send one write through both routes. They do not share object references, undo or rollback.

## What to do now

- **Groups:** select the tracks in Live and choose **Group Tracks**, as described in
  [usage](usage.md).
- **Levels:** use `live_meter_range`. For file measurements, analyze exported audio.
- **Revisit when** a stable Live release lists Extensions, or the SDK adds group creation or
  post-effects audio.
- **First trial:** use a separate beta installation and a disposable Set. Check the SDK's type
  definitions for group creation, then test file access, reconnection and undo.

## Why there is no example

The SDK needs a beta account, and its redistribution terms could not be checked. We did not use
copies from other repositories or write our own type stubs, because passing against those would not
show compatibility with the official SDK. Someone with beta access can add a read-only example that
lists tracks and their groups, without committing the SDK or build output.

## Sources

All were read on 2026-12-29.

- Official: [SDK page][sdk], [product page and FAQ][product], [announcement][blog] (June 2, 2026),
  [beta release notes][beta], [stable release notes][stable].
- Not read: Ableton's [Extensions FAQ][kb] in the Knowledge Base returned HTTP 403, and the full SDK
  reference is behind the beta sign-in.
- Third party: [ulm0/ableton-live-mcp][ulm0] (SDK 1.0.0-beta.1), [Ready Set limits][readyset] and
  [Arsenault notes][arsenault] (both SDK 1.0.0-beta.0).

[sdk]: https://ableton.github.io/extensions-sdk/
[product]: https://www.ableton.com/en/live/extensions
[blog]: https://www.ableton.com/en/blog/introducing-extensions-sdk/
[beta]: https://www.ableton.com/en/release-notes/live-12-beta/
[stable]: https://www.ableton.com/en/release-notes/live-12/
[kb]: https://help.ableton.com/hc/en-us/articles/27303428331420-Ableton-Extensions-FAQ
[ulm0]: https://github.com/ulm0/ableton-live-mcp
[readyset]: https://github.com/swwallowws/ready-set/blob/main/docs/ableton-sdk.md
[arsenault]: https://github.com/chris-arsenault/ableton-extensions/blob/main/docs/extensions-sdk.md
