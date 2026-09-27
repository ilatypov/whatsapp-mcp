---
name: local-transit
description: This skill should be used when the user asks when a bus, train, streetcar or the ION leaves or arrives, whether they have missed the last one, how long a trip takes, what is delayed, how to get somewhere by transit, when a VIA Rail train runs or where it is right now, or asks for a ride link (Lyft/Uber). Covers GO Transit, Grand River Transit, the ION, the TTC, York Region Transit (YRT/Viva) and VIA Rail from local data -- no browser, no API key.
---

# Local transit, rail and ride lookups

Three scripts answer these questions locally. Always call them by a path
that starts at the home directory, as written below — the shell expands the
leading `~`, and a relative path is refused by the watchers' permission
rules. A checkout somewhere other than `~/whatsapp-mcp` is called by its own
absolute path instead.

## Buses and regional trains (GO, GRT, ION, TTC, YRT)

```
~/whatsapp-mcp/transit_tools/transit next <stop>
~/whatsapp-mcp/transit_tools/transit trip <a> to <b>
~/whatsapp-mcp/transit_tools/transit stops <text>
~/whatsapp-mcp/transit_tools/transit alerts
```

Answers from a sqlite copy of the published GTFS feeds, with realtime delays
layered on where the agency publishes them. Flags: `--feed go|grt|ion|ttc|yrt`,
`-r/--route`, `-n <count>`, `--at "YYYY-MM-DD HH:MM"` (the agency's own
timezone; without it, now).

TTC covers Toronto, where a trip out of Waterloo ends: GO gets somebody to
Union and the subway and streetcars take them from there. Its schedules and
its realtime are both keyless. One quirk belongs to it and not to the others:
Toronto publishes a board that can start days in the future, so a query
inside that gap is answered by naming the window on disk rather than by
"nothing scheduled" — run `transit update ttc` if that window is stale.

YRT is the buses and Viva rapid routes of York Region — Vaughan, Markham,
Richmond Hill, Newmarket — north of the Toronto line. North York is not it:
that is a Toronto district, so its buses are `ttc`. Both YRT halves are
keyless. It publishes each terminal twice, as a name with no times and as
numbered platforms that carry them all; `next` skips the empty one, so ask
for "Richmond Hill Centre" rather than hunting for a platform.

A stop id is only unique inside one feed — GRT's 4023 is Columbia / Sundew
and YRT has a 4023 of its own — so a bare number matches in several feeds at
once. `next` and `trip` answer with the buses of the matched stop's own feed;
add `--feed` when the number is ambiguous and the wrong one comes back.

Times are the scheduled ones unless a live delay is shown. Say which you are
quoting. If nothing runs — late evening, a Sunday — say that plainly instead
of offering the next morning as though it were soon.

## VIA Rail

```
~/whatsapp-mcp/rail_tools/via station <text>
~/whatsapp-mcp/rail_tools/via status <number>
~/whatsapp-mcp/rail_tools/via trains [text]
~/whatsapp-mcp/rail_tools/via book <a> to <b> [--date]
```

VIA publishes only a live train tracker. That makes three limits real, not
stylistic:

* **No fares, no classes, no seat availability.** Nothing sells that data.
  Point at the booking page and quote no number.
* **A future date is an inference** — the times that train kept on the days
  it was seen running. Say so, and say when a train has not been observed on
  the weekday being asked about.
* **`status` only knows trains out today.** A train that is not running has
  no live board.

## Rides

```
~/whatsapp-mcp/ride_tools/ride lyft "<from>" to "<to>"
~/whatsapp-mcp/ride_tools/ride uber "<from>" to "<to>"
~/whatsapp-mcp/ride_tools/ride where "<text>"
```

Prints both resolved addresses, road distance, drive time, and a link that
opens the app with the trip filled in. Send the addresses **with** the link —
a place name can resolve to the wrong side of town. It cannot book and cannot
quote a fare; the app shows the price before the rider confirms.

### The user's own route in: "r:"

A message the user types in their self-chat prefixed `r:` is handed straight
to this script by the watcher — no model, no turn, no tokens:

```
r: home to Conestoga Mall
r: uber home to Union Station
r: both home to the airport
r: -p xl home to Pearson
r: where Kitchener GO
r: help
```

Lyft unless another service is named, and the bare word `home` becomes their
own address. So when all they want is one link, the useful answer is often
the line to type rather than the output of running the script yourself. Like
`w:`, the prefix sticks until they address something else.

### Every tool without a model: "x:"

`r:` is the ride script and `w:` is wadraft; `x:` is the general case. The
first word after the colon names one of this machine's tools and the rest is
that tool's own command line, run as typed — no model reads it and none reads
the output:

```
x: transit next 4023
x: t trip Waterloo to Union
x: via status 84
x: m from:anna since:week
x: help
```

Aliases: `t` transit, `v` via, `r` ride, `w` wadraft, `ref` waref, `m`/`mail`
mail-search, `show` mail-show, `drive` gdrive. The table is `RAW_TOOLS` in
`direct_session_watcher.py` and nothing outside it runs, so a word that isn't
a tool prints the list rather than reaching a shell. `x: help` shows the same
page, with any tool that isn't installed here marked. So when what the user
wants is one command's output verbatim, the useful answer is the line to type.

## Where "home" is

Not in these files. `WHATSAPP_HOME_ADDRESS` and `WHATSAPP_HOME_STOP` hold it,
and the scripts take an address or stop as an argument like any other.

## The usage, from the tools themselves

Generated by `bin/skill-help` out of each script's own `--help`, so a flag
renamed in the script is renamed here rather than quietly going stale. Read
it here instead of spending a call on `--help`, and re-run that script after
changing one of these tools.

<!-- help: transit_tools/transit --help -->
```
usage: transit [-h] [--db DB] [--feed FEED]
               {update,feeds,stops,routes,next,trip,alerts} ...

Ask GO Transit and Grand River Transit when the next one leaves.

transit update [feed ...]      download the GTFS feeds into sqlite
transit feeds                  what is loaded, and how fresh
transit stops <text>           find a stop id by name
transit routes [text]          list routes
transit next <stop text|id>    next departures, with live delays
transit trip <a> to <b>        next through services from a to b
transit alerts [feed]          current service alerts

positional arguments:
  {update,feeds,stops,routes,next,trip,alerts}

options:
  -h, --help            show this help message and exit
  --db DB
  --feed FEED           restrict to one feed: go, grt, ttc, yrt, ion
```
<!-- /help -->

<!-- help: rail_tools/via --help -->
```
usage: via [-h] {update,trains,status,station,stations,book} ...

Ask VIA Rail where a train is, and when one leaves a station.

  via update                    snapshot the live feed into the local cache
  via trains [text]             trains running now (filter by number/endpoints)
  via status <number>           one train's station board, scheduled vs live
  via station <text>            trains serving a station, live and remembered
  via stations [text]           find a station code by name
  via book <a> to <b> [--date]  the booking page for that trip (no fares)

VIA publishes no timetable feed and no fare or seat API -- this reads the
train tracker (live and recent instances only) and remembers what it sees,
so times for a future date are "what that train did", not a booked schedule.

positional arguments:
  {update,trains,status,station,stations,book}

options:
  -h, --help            show this help message and exit
```
<!-- /help -->

<!-- help: ride_tools/ride --help -->
```
usage: ride [-h] [-p PRODUCT] {uber,lyft,both,where} [words ...]

Hand somebody a ready-to-tap Uber or Lyft ride, without an app store round
trip.

positional arguments:
  {uber,lyft,both,where}
  words

options:
  -h, --help            show this help message and exit
  -p, --product PRODUCT
                        lyft, xl or lux -- Lyft only; Uber has no keyless way
                        to preselect one
```
<!-- /help -->
