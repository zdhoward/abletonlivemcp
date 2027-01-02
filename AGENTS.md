# Working in this repository

Rules for coding agents. [CONTRIBUTING.md](CONTRIBUTING.md) covers setup, style and packaging.

## Ableton Live

- Control Live only through the MCP tools. Never send it keystrokes, mouse input, window focus
  changes or accessibility queries, from any script. They have crashed Live and landed in other apps.
- There is no Save tool: Live offers scripts no way to save a Set (checked in 12.2 and 12.4.17).
  When a Set needs saving, say so and let the person press Ctrl+S.
- Test writes only in a disposable Set. Check which Set is open before the first write.
- Close or restart Live only when the open Set is disposable or the person says so.
- To call the MCP tools from a script or shell, use `scripts/mcp_call.py` (command line, or
  `from mcp_call import run`). It starts a fresh server, so it runs the current code.

## Testing budget

Test what we wrote: the request a tool sends, its refusals and its reply. Live's own features
(bounce, recording, playback, editing) already work.

- New or changed tool: one scenario in `scripts/final_cases/`, run once with
  `scripts/live_v2_final.py --only <id>`. A pass ends the Live testing of that tool.
- New behavior or bug fix: at most one small offline test. Extend an existing one where you can.
- Finish all edits first. Then reinstall and restart Live once, and run `python scripts/check_all.py`
  once with the project's virtual environment. The push reuses that pass.
- When a check fails, first decide whether the check or the tool is wrong, then rerun only that check.
- Go past this budget only when the person asks.

## Changes

- After editing `remote_script/`, reinstall it with `python -m abletonlivemcp.install <User Library>`
  and restart Live. `live_hello` reports whether the installed build matches.
- GitHub workflows are manual-dispatch only. Do not add automatic triggers or start runs.
- The root `.gitignore` is an allowlist. A new public file needs its own line there.
