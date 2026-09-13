# ride_tools

One script, `ride`, that turns "can someone get me from here to there" into a
link that opens Uber or Lyft with the trip already filled in.

    ride uber <from> to <to>     an Uber link, pickup and dropoff set
    ride lyft <from> to <to>     the same for Lyft
    ride both <from> to <to>     one of each
    ride where <text>            what an address resolves to, and to what else

    ride lyft "200 University Ave W, Waterloo, ON" to "Kitchener City Hall" -p xl

## What it does not do

**It does not book anything.** It writes a universal link; a person taps it,
sees the fare in the app, and confirms under their own account. Nothing here
can order or cancel a car, which is the point -- a watcher posts its answer
into a chat with no human review step in between, and "the bot called a car"
is not a mistake anybody should be able to make by typing a sentence.

**It does not quote a fare.** Lyft closed its public API to new developers,
and Uber's price endpoint needs a business-development approval and no longer
issues new server tokens. So there is no sanctioned way to get a price from
this machine, and the script says so rather than guessing. If a token does
turn up, put it in `UBER_SERVER_TOKEN` or the keyring entry
`uber/rides` / `server_token` and the estimate appears above the link; that
path is written but has never run against a live token.

**It does not know where you are.** Both endpoints are named by the caller.
A watcher that wants "a car home" to work names home in its own prompt, the
same way the transit tool is handled.

## What is real

Distance and driving time come from OSRM over the actual road network -- a
clear-roads floor, not a promise. Addresses resolve through Nominatim
(OpenStreetMap): free, keyless, one request a second, cached under
`~/.cache/ride`.

Geocoding a *place name* is the weak spot. "Kitchener GO" lands on a bus loop
ten kilometres from the station of that name, and a pickup pin in the wrong
part of town is worse than no answer, so every run prints the address it
actually resolved to and warns when other matches sat more than 2 km away.
Show that line to whoever is being sent the link; street plus city resolves
far more reliably than a building's nickname.

## Environment

All optional:

    RIDE_CONTACT_EMAIL   a contact address in the User-Agent, which
                         Nominatim's usage policy asks for
    UBER_CLIENT_ID       attribution id from an Uber developer app; the
                         link works without it
    LYFT_PARTNER_ID      the same for Lyft
    UBER_SERVER_TOKEN    fare estimates, if an approved account exists
