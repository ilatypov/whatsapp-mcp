# rail_tools

`via` — VIA Rail times, live delays and station boards, from the one feed
VIA actually publishes.

```
via update                    snapshot the live feed into the cache
via trains [text]             trains running now
via status <number>           one train, scheduled vs live, stop by stop
via station <text>            trains serving a station
via stations [text]           find a station code
via book <a> to <b> [--date]  the booking page for that trip
```

## What the data is

VIA publishes a train tracker (`tsimobile.viarail.ca/data/allData.json`) and
nothing else — no GTFS, no fare API, no seat availability. Its booking site
is a JavaScript app with no readable endpoint behind it. So:

* **Live and recent trains** are real: position, scheduled time and estimate
  at every stop, and the delay in minutes.
* **Future dates** are an inference. `update` remembers each train's
  scheduled station times and which weekdays it was seen running, so
  `via station kitchener` answers from what those trains did — not from a
  published timetable. Say so when quoting it.
* **Fares, classes and seats** are not available at any price. `via book`
  prints the booking page and refuses to guess a number.

The cache is a single JSON file at `~/.cache/transit/via.json`, alongside the
GTFS sqlite. Nothing is written anywhere else, and no key is needed.

`via-rail.timer` runs `via update` daily; the weekday coverage in
`via station` output fills in as the days go by.

## Stdlib only

Same as `transit_tools`: `urllib` and `json`, no dependency to install. An
unknown time comes back from the feed as an HTML entity rather than null,
which is why times are validated before being sliced.
