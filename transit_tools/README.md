# transit_tools

Answers "when is the next one" for **GO Transit**, **Grand River Transit**,
**ION light rail**, the **TTC** and **York Region Transit** from a local
sqlite copy of their GTFS feeds, with live delays layered on from each
agency's GTFS-realtime endpoint.

A query costs one local sqlite read (~0.1 s) plus, optionally, one small
protobuf fetch. Nothing is scraped and no browser is involved.

## Quick start

```
transit_tools/transit update          # downloads every feed
transit_tools/transit next "Bridgeport Rd. / Albert"
transit_tools/transit trip "Oakville GO" to "Union Station"
```

## Commands

```
transit update [go|grt|ttc ...]   download feeds into sqlite
transit feeds                     what is loaded, and how fresh
transit stops <text>              find a stop id by name
transit routes [text]             list routes
transit next <stop>               next departures + live delays
transit trip <a> to <b>           through services from a to b
transit alerts                    current service alerts
```

Useful flags: `--feed go|grt|ion|ttc|yrt` to restrict an agency, `-r/--route` to
pin a route, `-n` for how many, `--at "YYYY-MM-DD HH:MM"` to ask about
another moment (interpreted in the agency's own timezone), `--no-rt` to
skip the realtime fetch, `--all` on `next` to include every stop whose
name matched rather than just the best one.

A stop id is unique only inside its own feed -- GRT's 4023 is Columbia /
Sundew and YRT has a 4023 of its own -- so `next` and `trip` answer with the
buses of the matched stop's own feed, and `--feed` settles which one when a
bare number is ambiguous.

A stop can be given as a name fragment, a stop id, or a stop code. Name
matching prefers an exact name, then a prefix, then the shortest match,
so `"Union Station"` resolves to `Union Station GO` rather than to
`Union Station Bus Terminal`.

## The database

Lives at `~/.cache/transit/transit.db` — outside the repo, rebuildable at
any time with `transit update`. Every table carries a `feed` column, so
all three agencies share one file and can be queried together.

Sizes after a load: GO 2.19 M stop_times / 130 k trips, GRT 312 k / 10.8 k,
ION 7.6 k / 473.

GTFS times past midnight (`25:30:00`) are stored as seconds from the
service day's midnight, and `next` searches yesterday's service day as
well as today's, so a 00:53 departure belonging to Sunday shows up when
you ask at 00:30 on Monday.

Neither feed ships `calendar.txt`; both list every service day explicitly
in `calendar_dates.txt`. The loader handles either form.

## Feeds

| feed  | static GTFS                          | realtime |
|-------|--------------------------------------|----------|
| `go`  | assets.metrolinx.com GO-GTFS.zip     | API key needed |
| `grt` | webapps.regionofwaterloo.ca feed 1   | open |
| `ion` | webapps.regionofwaterloo.ca feed 2   | alerts only |

**GRT/ION TLS.** Their server offers a Diffie-Hellman key that modern
OpenSSL rejects outright (`dh key too small`), so those fetches shell out
to curl with `--ciphers DEFAULT@SECLEVEL=0`. Python's urllib cannot be
talked into it.

**GO realtime** needs a free key from <https://api.openmetrolinx.com>.
Put it in `$METROLINX_API_KEY`, or in the desktop keyring under service
`openmetrolinx`. Without it the schedule still works; `next` prints a
note and carries on.

## Realtime without a protobuf dependency

`gtfsdb.py` decodes the GTFS-realtime wire format directly and reads
fields by number, rather than pulling in `gtfs-realtime-bindings` and a
generated `_pb2` module. It is about sixty lines and covers what the
tool needs: trip updates and alerts.

Some feeds publish a `delay`; others publish only a predicted timestamp.
`next` accepts either, subtracting the scheduled time when only a
timestamp is given.

## Weekly refresh

```
systemctl --user enable --now transit-gtfs.timer
```

Units are in `systemd/transit-gtfs.{service,timer}`. Feeds are
republished every few weeks; the timer keeps the local copy inside its
service window.
