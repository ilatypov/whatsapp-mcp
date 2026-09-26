"""The feed table, and telling "no buses" apart from "no data".

TTC is the fourth feed. Toronto publishes both halves keylessly -- the
schedules on their open-data portal, realtime on bustime.ttc.ca -- and it is
what answers anything past Union, where GO's own trips end. It also brings
the one failure mode the other three do not: the published zip can start days
in the future, so a query inside that gap comes back empty for want of data
rather than for want of service, and the answer has to say which.
"""

import os
import sqlite3
import sys
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "transit_tools"))

import gtfsdb as G  # noqa: E402


class FeedTableTests(unittest.TestCase):
    def test_toronto_is_on_the_map(self):
        self.assertIn("ttc", G.FEEDS)
        self.assertEqual(G.FEEDS["ttc"]["name"], "TTC")

    def test_every_toronto_url_is_keyless(self):
        # The point of adding it: no registration, no key_env, nothing to
        # expire -- so it needs none of GO's key machinery.
        spec = G.FEEDS["ttc"]
        self.assertNotIn("key_env", spec)
        urls = [spec["static"]] + list(spec["rt"].values())
        for url in urls:
            self.assertNotIn("{key}", url)
            self.assertTrue(url.startswith("https://"))

    def test_realtime_covers_trips_vehicles_and_alerts(self):
        self.assertEqual(set(G.FEEDS["ttc"]["rt"]),
                         {"tripupdates", "vehicles", "alerts"})

    def test_its_tls_is_modern_enough_to_skip_the_curl_detour(self):
        self.assertFalse(G.FEEDS["ttc"].get("weak_dh", False))

    def test_the_url_the_feed_loader_would_fetch_resolves_to_a_zip(self):
        self.assertTrue(G.FEEDS["ttc"]["static"].endswith(".zip"))


class WindowTests(unittest.TestCase):
    """out_of_window: which loaded feeds have nothing to say about a date."""

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(G.SCHEMA)
        self.db.executemany(
            "INSERT INTO feeds (feed, name, start_date, end_date) VALUES (?,?,?,?)",
            [("grt", "Grand River Transit", "20260917", "20261220"),
             ("ttc", "TTC", "20260930", "20261030"),
             ("new", "Just fetched", None, None)])

    def when(self, day, hhmm="12:00"):
        return datetime.strptime(f"{day} {hhmm}", "%Y%m%d %H:%M").replace(
            tzinfo=ZoneInfo("America/Toronto"))

    def test_a_board_that_has_not_started_yet_is_named(self):
        gaps = G.out_of_window(self.db, ["grt", "ttc"], self.when("20260926"))
        self.assertEqual(gaps, [("ttc", "20260930", "20261030")])

    def test_inside_the_window_there_is_nothing_to_report(self):
        self.assertEqual(G.out_of_window(self.db, ["grt", "ttc"],
                                         self.when("20261001")), [])

    def test_an_expired_board_is_named_too(self):
        self.assertEqual(
            [f for f, _a, _b in G.out_of_window(self.db, ["grt", "ttc"],
                                                self.when("20270101"))],
            ["grt", "ttc"])

    def test_the_first_and_last_day_of_the_window_are_inside_it(self):
        for day in ("20260930", "20261030"):
            self.assertEqual(G.out_of_window(self.db, ["ttc"], self.when(day)), [])

    def test_a_feed_with_no_dates_is_not_blamed(self):
        # Nothing is known about its coverage, so "no service" is not a claim
        # this function is entitled to make about it.
        self.assertEqual(G.out_of_window(self.db, ["new"], self.when("20260926")), [])

    def test_a_feed_that_was_never_loaded_is_not_blamed_either(self):
        self.assertEqual(G.out_of_window(self.db, ["go"], self.when("20260926")), [])


if __name__ == "__main__":
    unittest.main()
