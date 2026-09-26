---
name: local-transit
description: This skill should be used when the user asks when a bus, train, streetcar or the ION leaves or arrives, whether they have missed the last one, how long a trip takes, what is delayed, how to get somewhere by transit, when a VIA Rail train runs or where it is right now, or asks for a ride link (Lyft/Uber). Covers GO Transit, Grand River Transit, the ION, the TTC and VIA Rail from local data -- no browser, no API key.
---

# Local transit, rail and ride lookups

Three scripts answer these questions locally. Always call them by a path
that starts at the home directory, as written below — the shell expands the
leading `~`, and a relative path is refused by the watchers' permission
rules. A checkout somewhere other than `~/whatsapp-mcp` is called by its own
absolute path instead.

## Buses and regional trains (GO, GRT, ION, TTC)

```
~/whatsapp-mcp/transit_tools/transit next <stop>
~/whatsapp-mcp/transit_tools/transit trip <a> to <b>
~/whatsapp-mcp/transit_tools/transit stops <text>
~/whatsapp-mcp/transit_tools/transit alerts
```

Answers from a sqlite copy of the published GTFS feeds, with realtime delays
layered on where the agency publishes them. Flags: `--feed go|grt|ion|ttc`,
`-r/--route`, `-n <count>`, `--at "YYYY-MM-DD HH:MM"` (the agency's own
timezone; without it, now).

TTC covers Toronto, where a trip out of Waterloo ends: GO gets somebody to
Union and the subway and streetcars take them from there. Its schedules and
its realtime are both keyless. One quirk belongs to it and not to the others:
Toronto publishes a board that can start days in the future, so a query
inside that gap is answered by naming the window on disk rather than by
"nothing scheduled" — run `transit update ttc` if that window is stale.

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
