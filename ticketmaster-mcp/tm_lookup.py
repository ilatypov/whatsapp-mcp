#!/usr/bin/env python3
"""Ticketmaster event lookup against the official Discovery API.

Exists because the claude.ai Ticketmaster *connector* refuses this client
("client not permitted", rejected during the MCP initialize handshake), so
the family watcher had no way to answer concert questions with real data.

Deliberately API-backed rather than scraping www.ticketmaster.ca: that site
returns HTTP 403 to headless browsers and serves an anti-bot challenge
(iamNotaRobot.js / abuse-component.js) instead of results. Getting past that
means defeating bot detection, which is not something this repo does. The
Discovery API is free, keyed, and sanctioned for exactly this use.

Limitation inherited from that choice: Discovery exposes event-level
availability (on-sale status + current price range), not a seat map with
per-seat inventory. Seat-level data is partner-only.

Output is intentionally terse -- this script is called by an LLM watcher, so
every line it prints costs tokens.
"""

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request

API_ROOT = "https://app.ticketmaster.com/discovery/v2"

# Key lookup order: env var first (easy to override per-invocation), then the
# user's keyring, which is where every other credential in this setup lives.
KEYRING_SERVICE = "ticketmaster/discovery"
KEYRING_USERNAME = "apikey"


class MissingKey(RuntimeError):
    pass


def api_key():
    key = os.environ.get("TICKETMASTER_API_KEY")
    if key:
        return key.strip()
    try:
        import keyring
    except ImportError:
        keyring = None
    if keyring is not None:
        try:
            key = keyring.get_password(KEYRING_SERVICE, KEYRING_USERNAME)
        except Exception:
            key = None
        if key:
            return key.strip()
    raise MissingKey(
        "No Ticketmaster Discovery API key. Get a free one at "
        "https://developer.ticketmaster.com/ (Consumer Key), then store it: "
        f"keyring.set_password('{KEYRING_SERVICE}', '{KEYRING_USERNAME}', '<key>') "
        "or export TICKETMASTER_API_KEY."
    )


def call(path, **params):
    params = {k: v for k, v in params.items() if v not in (None, "")}
    params["apikey"] = api_key()
    url = f"{API_ROOT}/{path}?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:400]
        # 401 here almost always means a bad/expired key rather than a bad
        # query, so say that rather than dumping raw Ticketmaster JSON.
        if exc.code == 401:
            raise RuntimeError("Ticketmaster rejected the API key (401).") from exc
        raise RuntimeError(f"Ticketmaster API HTTP {exc.code}: {body}") from exc


def venue_of(event):
    venues = event.get("_embedded", {}).get("venues") or []
    if not venues:
        return ""
    v = venues[0]
    city = (v.get("city") or {}).get("name", "")
    region = (v.get("state") or {}).get("stateCode") or (v.get("country") or {}).get("countryCode", "")
    return ", ".join(p for p in (v.get("name", ""), city, region) if p)


def price_of(event):
    ranges = event.get("priceRanges") or []
    if not ranges:
        return "price n/a"
    lo = min(r.get("min", 0) for r in ranges)
    hi = max(r.get("max", 0) for r in ranges)
    cur = ranges[0].get("currency", "")
    return f"{lo:.0f}-{hi:.0f} {cur}".strip()


def when_of(event):
    start = (event.get("dates") or {}).get("start") or {}
    date = start.get("localDate", "?")
    time = start.get("localTime", "")
    return f"{date} {time[:5]}".strip()


def status_of(event):
    """Availability at event granularity -- the finest the API offers."""
    code = ((event.get("dates") or {}).get("status") or {}).get("code", "unknown")
    sales = ((event.get("sales") or {}).get("public") or {})
    if code == "onsale" and sales.get("startDateTime"):
        return "onsale"
    return code


def summarize(event):
    return " | ".join([
        event.get("name", "?"),
        when_of(event),
        venue_of(event) or "venue n/a",
        status_of(event),
        price_of(event),
        event.get("url", ""),
    ])


def cmd_search(args):
    data = call(
        "events.json",
        keyword=args.query,
        countryCode=args.country,
        city=args.city,
        size=args.size,
        sort="date,asc",
    )
    events = data.get("_embedded", {}).get("events") or []
    if not events:
        print(f"No Ticketmaster events found for {args.query!r}"
              + (f" in {args.country}" if args.country else ""))
        return
    print(f"{len(events)} event(s) for {args.query!r}"
          + (f" in {args.country}" if args.country else "") + ":")
    for e in events:
        print(f"  [{e.get('id')}] {summarize(e)}")


def cmd_event(args):
    data = call(f"events/{args.event_id}.json")
    print(summarize(data))
    limit = (data.get("ticketLimit") or {}).get("info")
    if limit:
        print(f"ticket limit: {limit}")
    seatmap = (data.get("seatmap") or {}).get("staticUrl")
    if seatmap:
        print(f"seatmap: {seatmap}")
    # Per-seat inventory is partner-only; be explicit so the caller does not
    # report a price range as if it were a seat count.
    print("note: per-seat availability is not exposed by the Discovery API; "
          "open the event URL for the live seat map.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("search", help="search events by keyword")
    s.add_argument("query")
    s.add_argument("--country", default="CA", help="ISO country code (default CA)")
    s.add_argument("--city", default=None)
    s.add_argument("--size", type=int, default=5, help="max results (default 5)")
    s.set_defaults(func=cmd_search)

    e = sub.add_parser("event", help="details for one event id")
    e.add_argument("event_id")
    e.set_defaults(func=cmd_event)

    args = parser.parse_args(argv)
    try:
        args.func(args)
    except (MissingKey, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
