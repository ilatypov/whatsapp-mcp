#!/usr/bin/env python3
"""Local MCP server exposing Ticketmaster event lookup.

Replaces the claude.ai "Ticketmaster" connector, which rejects this client
during the MCP initialize handshake ("client not permitted", JSON-RPC -32600)
and therefore exposes no tools at all to Claude Code / the family watcher.

All real work lives in tm_lookup.py so the same logic is usable as a plain
CLI (cheaper than a tool round-trip when a shell is already open).
"""

import io
from contextlib import redirect_stdout

from mcp.server.mcpserver import MCPServer

import tm_lookup

mcp = MCPServer("ticketmaster")


def _run(argv):
    """Run a tm_lookup subcommand and return what it printed.

    tm_lookup is print-oriented (it is a CLI first); capturing stdout keeps
    one formatting implementation instead of two that can drift.
    """
    buf = io.StringIO()
    with redirect_stdout(buf):
        try:
            tm_lookup.main(argv)
        except (tm_lookup.MissingKey, RuntimeError) as exc:
            return f"Ticketmaster lookup failed: {exc}"
    return buf.getvalue().strip() or "(no output)"


@mcp.tool()
def search_events(query: str, country: str = "CA", city: str = "", size: int = 5) -> str:
    """Search Ticketmaster for events matching a keyword (artist, team, show).

    Returns one compact line per event: name, local date/time, venue, on-sale
    status, current price range, and the ticket URL. Per-seat availability is
    not available -- open the URL for the live seat map.
    """
    argv = ["search", query, "--country", country, "--size", str(max(1, min(size, 20)))]
    if city:
        argv += ["--city", city]
    return _run(argv)


@mcp.tool()
def event_details(event_id: str) -> str:
    """Details for one Ticketmaster event id (from search_events output).

    Includes on-sale status, price range, per-order ticket limit, and a static
    seat-map image URL when the venue publishes one.
    """
    return _run(["event", event_id])


if __name__ == "__main__":
    mcp.run()
