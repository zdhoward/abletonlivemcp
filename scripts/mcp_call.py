"""Call MCP tools on a fresh abletonlivemcp stdio server, bypassing the host's cached config.

Command line::

    python scripts/mcp_call.py [--toolsets core,automation] TOOL [JSON_ARGS | @file.json]
    python scripts/mcp_call.py --list                 # tool names for the chosen toolsets
    python scripts/mcp_call.py --batch @calls.json    # JSON list of [tool, args]

From another script, instead of writing one more client::

    sys.path.insert(0, "scripts")
    from mcp_call import run

    async def work(call):
        tracks = await call("live_get_tracks")        # the tool's result as a dict
        await call("live_set_mixer", targets=[...])   # raises ToolFailed when the tool refuses

    run(work)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


class ToolFailed(Exception):
    """A tool refused or failed; the text is the server's own message."""


def _failed(result) -> bool:
    return bool(getattr(result, "is_error", getattr(result, "isError", False)))


def _text(result) -> str:
    return "\n".join(str(getattr(c, "text", c)) for c in result.content)


@asynccontextmanager
async def connect(toolsets: str = "all"):
    """An initialised MCP session on a fresh server with ``toolsets``."""
    env = {**os.environ, "ABLETONLIVEMCP_TOOLSETS": toolsets}
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "abletonlivemcp.server"], env=env
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        yield session


def run(work, toolsets: str = "all"):
    """Run ``await work(call)``, where ``await call(tool, **args)`` returns the result dict."""

    async def main():
        async with connect(toolsets) as session:

            async def call(tool, **args):
                result = await session.call_tool(tool, args)
                if _failed(result):
                    raise ToolFailed(f"{tool}: {_text(result)}")
                return json.loads(_text(result))

            try:
                return await work(call), None
            except Exception as exc:  # noqa: BLE001 - raised below, outside the task groups
                return None, exc

    value, error = asyncio.run(main())
    if error is not None:
        raise error
    return value


def _load(text: str):
    if text.startswith("@"):
        with open(text[1:], encoding="utf-8-sig") as f:
            return json.load(f)
    return json.loads(text)


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--toolsets", default="core,automation")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--batch", help="JSON list of [tool, args] (or @file)")
    ap.add_argument("tool", nargs="?")
    ap.add_argument("args", nargs="?", default="{}")
    ns = ap.parse_args()
    async with connect(ns.toolsets) as session:
        if ns.list:
            for t in (await session.list_tools()).tools:
                print(t.name)
            return 0
        rc = 0
        for tool, args in _load(ns.batch) if ns.batch else [[ns.tool, _load(ns.args)]]:
            result = await session.call_tool(tool, args)
            rc |= int(_failed(result))
            print(f"## {tool}{' (ERROR)' if _failed(result) else ''}")
            print(_text(result))
        return rc


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
