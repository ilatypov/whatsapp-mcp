# ticketmaster-mcp

Local MCP server giving the family watcher real Ticketmaster event data.

## Why this exists

The claude.ai `Ticketmaster` connector rejects this client during the MCP
`initialize` handshake (`-32600: client not permitted`) and so exposes no
tools at all to Claude Code. This server replaces it.

## Why the API and not the website

The original plan was headless Chromium against
`https://www.ticketmaster.ca/search?q=...`, clicking into events and reading
seat maps. That does not work: the search page returns **HTTP 403** to a
headless browser and serves an anti-bot challenge
(`iamNotaRobot.js`, `abuse-component.js`) instead of results. Making it work
would mean defeating that detection, which this repo does not do.

The official **Discovery API** is free, keyed, and sanctioned for this use.

**Trade-off:** Discovery gives event-level availability -- on-sale status and
the current price range -- but not per-seat inventory or a live seat map.
Seat-level data is partner-only. The tools say so explicitly, and the watcher
prompt tells the bot never to claim seat counts.

## Setup

Needs a free Consumer Key from <https://developer.ticketmaster.com/>:

    ticketmaster-mcp/.venv/bin/python -c \
      "import keyring; keyring.set_password('ticketmaster/discovery','apikey','<KEY>')"

`TICKETMASTER_API_KEY` in the environment overrides the keyring.

## Use

As a CLI (cheapest -- no tool round-trip):

    ticketmaster-mcp/.venv/bin/python ticketmaster-mcp/tm_lookup.py search "Jacob Collier"
    ticketmaster-mcp/.venv/bin/python ticketmaster-mcp/tm_lookup.py search "Jacob Collier" --city Toronto --size 5
    ticketmaster-mcp/.venv/bin/python ticketmaster-mcp/tm_lookup.py event <EVENT_ID>

As an MCP server (registered in `~/.claude.json` under this project):
tools `mcp__ticketmaster__search_events` and `mcp__ticketmaster__event_details`.
