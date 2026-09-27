"""York Region Transit, and the stop ids two feeds now share.

YRT is the fifth feed: the buses and Viva routes north of Toronto, keyless on
both halves. Adding it broke an assumption nothing had tested, because a GTFS
stop id is only unique inside its own feed -- GRT's 4023 is Columbia / Sundew,
and YRT has a 4023 of its own -- so a bare id had been answering with two
agencies' buses mixed into one board. It also publishes terminals as stops
with no times of their own, which the shortest-name-wins match would pick.
"""

import importlib.util
import sqlite3
import sys
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "transit_tools"))

import gtfsdb as G  # noqa: E402

_spec = importlib.util.spec_from_loader(
    "transit_cli",
    importlib.machinery.SourceFileLoader("transit_cli", str(ROOT / "transit_tools" / "transit")))
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)

TZ = ZoneInfo("America/Toronto")


class FeedTableTests(unittest.TestCase):
    def test_york_region_is_on_the_map(self):
        self.assertIn("yrt", G.FEEDS)
        self.assertEqual(G.FEEDS["yrt"]["name"], "York Region Transit")

    def test_both_halves_are_keyless(self):
        spec = G.FEEDS["yrt"]
        self.assertNotIn("key_env", spec)
        for url in [spec["static"]] + list(spec["rt"].values()):
            self.assertNotIn("{key}", url)
            self.assertTrue(url.startswith("https://"))

    def test_realtime_covers_trips_vehicles_and_alerts(self):
        self.assertEqual(set(G.FEEDS["yrt"]["rt"]),
                         {"tripupdates", "vehicles", "alerts"})

    def test_its_tls_is_modern_enough_to_skip_the_curl_detour(self):
        self.assertFalse(G.FEEDS["yrt"].get("weak_dh", False))

    def test_the_static_url_is_a_zip(self):
        self.assertTrue(G.FEEDS["yrt"]["static"].endswith(".zip"))

    def test_north_york_is_not_it(self):
        # North York is a Toronto district, so its buses are the ttc feed;
        # the comment above the entry has to keep saying so.
        src = (ROOT / "transit_tools" / "gtfsdb.py").read_text()
        head = src[:src.index('"yrt": {')]
        self.assertIn("North York itself is Toronto", head)


def a_db():
    """Two feeds that both call a stop 4023, plus a terminal with no times."""
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(G.SCHEMA)
    db.executescript(G.INDEXES)
    db.executemany("INSERT INTO feeds (feed, name, start_date, end_date) VALUES (?,?,?,?)",
                   [("grt", "Grand River Transit", "20260101", "20261231"),
                    ("yrt", "York Region Transit", "20260101", "20261231")])
    db.executemany("INSERT INTO agency (feed, agency_id, agency_name, agency_timezone) "
                   "VALUES (?,?,?,?)",
                   [("grt", "GRT", "Grand River Transit", "America/Toronto"),
                    ("yrt", "YRT", "York Region Transit", "America/Toronto")])
    db.executemany("INSERT INTO stops (feed, stop_id, stop_code, stop_name) VALUES (?,?,?,?)",
                   [("grt", "4023", "4023", "Columbia / Sundew"),
                    ("yrt", "4023", "4023", "Yonge / Elgin Mills"),
                    ("yrt", "10", "10", "RICHMOND HILL CENTRE"),
                    ("yrt", "9820", "9820", "RICHMOND HILL CENTRE PLATFORM 1")])
    db.executemany("INSERT INTO routes (feed, route_id, route_short_name, route_long_name) "
                   "VALUES (?,?,?,?)",
                   [("grt", "31", "31", "Conestoga Station"),
                    ("yrt", "77", "077", "Finch GO Bus Terminal"),
                    ("yrt", "pur", "purple", "Cornell Bus Terminal")])
    db.executemany("INSERT INTO trips (feed, trip_id, route_id, service_id, trip_headsign) "
                   "VALUES (?,?,?,?,?)",
                   [("grt", "t31", "31", "wk", "Conestoga Station"),
                    ("yrt", "t77", "77", "wk", "Finch GO Bus Terminal"),
                    ("yrt", "tpur", "pur", "wk", "Cornell Bus Terminal")])
    db.executemany("INSERT INTO stop_times (feed, trip_id, stop_id, stop_sequence, "
                   "arrival_s, departure_s) VALUES (?,?,?,?,?,?)",
                   [("grt", "t31", "4023", 1, 31800, 31800),     # 08:50
                    ("yrt", "t77", "4023", 1, 32400, 32400),     # 09:00
                    ("yrt", "tpur", "9820", 1, 33000, 33000)])   # 09:10
    db.executemany("INSERT INTO calendar (feed, service_id, monday, tuesday, wednesday, "
                   "thursday, friday, saturday, sunday, start_date, end_date) "
                   "VALUES (?,?,'1','1','1','1','1','1','1',?,?)",
                   [("grt", "wk", "20260101", "20261231"),
                    ("yrt", "wk", "20260101", "20261231")])
    return db


class Args:
    def __init__(self, **kw):
        self.feed = None
        self.route = None
        self.limit = 8
        self.at = "2026-09-26 08:00"
        self.all = False
        self.no_rt = True
        self.__dict__.update(kw)


class SharedStopIdTests(unittest.TestCase):
    def setUp(self):
        self.db = a_db()
        self.when = datetime(2026, 9, 26, 8, 0, tzinfo=TZ)

    def test_a_feed_set_is_as_good_as_a_feed_name(self):
        self.assertEqual(G.feed_list(self.db, "yrt"), ["yrt"])
        self.assertEqual(sorted(G.feed_list(self.db, {"grt", "yrt"})), ["grt", "yrt"])
        self.assertEqual(sorted(G.feed_list(self.db, None)), ["grt", "yrt"])

    def test_unrestricted_departures_still_mix_the_feeds(self):
        # The old behaviour, kept: asking every feed about 4023 is a fair
        # question, it just is not what resolving one stop name means.
        deps = G.departures(self.db, ["4023"], when=self.when)
        self.assertEqual(sorted(d["feed"] for d in deps), ["grt", "yrt"])

    def test_the_home_stop_answers_with_its_own_buses_only(self):
        rows = cli._by_id(self.db, "4023", None)
        rows = [r for r in rows if r["stop_name"] == "Columbia / Sundew"]
        deps = G.departures(self.db, ["4023"], when=self.when,
                            feed={r["feed"] for r in rows})
        self.assertEqual([d["route"] for d in deps], ["31"])

    def test_naming_a_feed_picks_that_feeds_stop(self):
        rows = cli._by_id(self.db, "4023", "yrt")
        self.assertEqual([r["stop_name"] for r in rows], ["Yonge / Elgin Mills"])

    def test_naming_no_feed_finds_both(self):
        self.assertEqual(sorted(r["feed"] for r in cli._by_id(self.db, "4023", None)),
                         ["grt", "yrt"])


class TerminalWithoutTimesTests(unittest.TestCase):
    def setUp(self):
        self.db = a_db()

    def test_a_platform_beats_the_terminal_that_has_no_times(self):
        rows = G.find_stops(self.db, "RICHMOND HILL CENTRE", feed="yrt")
        self.assertEqual(rows[0]["stop_name"], "RICHMOND HILL CENTRE")  # shortest wins
        kept = cli._served(self.db, rows)
        self.assertEqual([r["stop_name"] for r in kept],
                         ["RICHMOND HILL CENTRE PLATFORM 1"])

    def test_a_stop_nothing_serves_is_still_returned_when_it_is_all_there_is(self):
        rows = G.find_stops(self.db, "RICHMOND HILL CENTRE", feed="yrt")
        only_hub = [r for r in rows if r["stop_name"] == "RICHMOND HILL CENTRE"]
        self.assertEqual(cli._served(self.db, only_hub), only_hub)


class ThroughTripTests(unittest.TestCase):
    def setUp(self):
        self.db = a_db()
        self.when = datetime(2026, 9, 26, 8, 0, tzinfo=TZ)

    def test_no_through_service_between_feeds(self):
        # 4023 exists in both feeds; without the overlap rule a GRT origin and
        # a YRT destination would match inside whichever feed holds both ids.
        rides = G.trips_between(self.db, ["4023"], ["9820"], when=self.when,
                                feed={"grt"} & {"yrt"} or None)
        self.assertTrue(all(r["feed"] == "yrt" for r in rides))


if __name__ == "__main__":
    unittest.main()
