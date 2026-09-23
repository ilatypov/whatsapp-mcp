---
name: local-transit
description: This skill should be used when the user asks when a bus, train or the ION leaves or arrives, whether they have missed the last one, how long a trip takes, what is delayed, how to get somewhere by transit, when a VIA Rail train runs or where it is right now, or asks for a ride link (Lyft/Uber). Covers GO Transit, Grand River Transit, the ION and VIA Rail from local data -- no browser, no API key.
---

# Local transit, rail and ride lookups

Three scripts answer these questions locally. Always call them by a path
that starts at the home directory, as written below — the shell expands the
leading `~`, and a relative path is refused by the watchers' permission
rules. A checkout somewhere other than `~/whatsapp-mcp` is called by its own
absolute path instead.

## Buses and regional trains (GO, GRT, ION)

```
~/whatsapp-mcp/transit_tools/transit next <stop>
~/whatsapp-mcp/transit_tools/transit trip <a> to <b>
~/whatsapp-mcp/transit_tools/transit stops <text>
~/whatsapp-mcp/transit_tools/transit alerts
```

Answers from a sqlite copy of the published GTFS feeds, with realtime delays
layered on where the agency publishes them. Flags: `--feed go|grt|ion`,
`-r/--route`, `-n <count>`, `--at "YYYY-MM-DD HH:MM"` (the agency's own
timezone; without it, now).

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

## Where "home" is

Not in these files. `WHATSAPP_HOME_ADDRESS` and `WHATSAPP_HOME_STOP` hold it,
and the scripts take an address or stop as an argument like any other.
