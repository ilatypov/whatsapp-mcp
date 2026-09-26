"""The ride lane: "r: home to Conestoga Mall" with no model behind it.

Same bargain as the wadraft lane. A ride link is one command's worth of work
-- two geocodes, a road distance, a URL -- so a session that would only have
run that command is a turn spent on nothing. What this lane adds over typing
the script's own argv is three conveniences: Lyft by default, a leading flag
tolerated, and the bare word "home" standing for the owner's address.
"""

import os
import sys
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("WHATSAPP_DIRECT_CHAT_JID", "self@s.whatsapp.net")

import lanes  # noqa: E402
import direct_session_watcher as d  # noqa: E402

HOME = "1 Example Road, Springfield, Ontario"
TRIP = ("from  1, Example Road, Springfield\n"
        "to    Conestoga Mall, 550, King Street North\n"
        "10.5 km, about 18 min driving with clear roads\n"
        "\nLyft:\nhttps://lyft.com/ride?id=lyft&pickup=1\n")


class Proc:
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout, self.stderr, self.returncode = stdout, stderr, returncode


class PrefixTests(unittest.TestCase):
    """It is a built-in lane, so it routes and is listed like one."""

    def test_the_prefix_is_recognised_without_a_lane_map_entry(self):
        self.assertEqual(lanes.split_prefix("r: home to Union", {}),
                         ("r", "home to Union"))

    def test_it_is_offered_when_the_watcher_asks_which_lane(self):
        self.assertIn("r:", lanes.prefix_menu({}))

    def test_a_ride_answer_says_which_lane_wrote_it(self):
        self.assertEqual(d.lane_tag(lanes.RIDE_PREFIX, None), "[r] ")

    def test_a_colon_in_an_address_is_not_a_prefix(self):
        self.assertEqual(lanes.split_prefix("note: order a car", {}),
                         (None, "note: order a car"))


class ArgvTests(unittest.TestCase):
    def setUp(self):
        p = unittest.mock.patch.object(d, "HOME_ADDRESS", HOME)
        p.start()
        self.addCleanup(p.stop)

    def test_a_bare_trip_gets_this_chat_s_usual_service(self):
        self.assertEqual(d.ride_argv("Union Station to Casa Loma")[0], "lyft")

    def test_a_named_service_is_left_alone(self):
        for service in ("uber", "lyft", "both", "where"):
            self.assertEqual(d.ride_argv(f"{service} a to b")[0], service)

    def test_a_leading_flag_still_finds_the_service(self):
        self.assertEqual(d.ride_argv("-p xl home to Pearson")[:3],
                         ["lyft", "-p", "xl"])

    def test_home_becomes_the_owner_s_own_address(self):
        self.assertEqual(d.ride_argv("home to Union"), ["lyft", HOME, "to", "Union"])

    def test_home_in_russian_too(self):
        self.assertEqual(d.ride_argv("uber дом to Union")[1], HOME)

    def test_an_address_is_kept_whole_when_it_is_quoted(self):
        self.assertEqual(d.ride_argv('uber "1 Front St W, Toronto" to home')[1],
                         "1 Front St W, Toronto")

    def test_an_odd_quote_still_runs(self):
        # The script says what it made of the words; an error about quoting
        # would be a worse answer than the trip it can still resolve.
        self.assertIn("to", d.ride_argv('lyft "home to Union'))

    def test_without_a_home_address_the_word_is_passed_through(self):
        with unittest.mock.patch.object(d, "HOME_ADDRESS", ""):
            self.assertEqual(d.ride_argv("home to Union")[1], "home")


class MessageTests(unittest.TestCase):
    """What reaches the phone: a fence for the addresses, bare URLs to tap."""

    def run_ride(self, text, **kw):
        with unittest.mock.patch.object(d.subprocess, "run",
                                        return_value=Proc(text, **kw)):
            return d.run_ride("home to Conestoga Mall")

    def test_the_link_is_outside_the_fence_so_it_can_be_tapped(self):
        reply = self.run_ride(TRIP)
        link = "https://lyft.com/ride?id=lyft&pickup=1"
        self.assertIn(f"\n{link}", reply)
        self.assertNotIn(f"{link}\n```", reply)

    def test_the_addresses_are_fenced_so_whatsapp_cannot_eat_them(self):
        reply = self.run_ride(TRIP)
        self.assertTrue(reply.startswith("```\n"))
        self.assertIn("1, Example Road", reply.split("```")[1])

    def test_every_answer_says_the_ride_is_not_booked(self):
        self.assertIn("nothing is booked", self.run_ride(TRIP))

    def test_a_warning_about_another_match_survives(self):
        reply = self.run_ride(TRIP.replace("Lyft:", "(to also matched 1 other place)\nLyft:"))
        self.assertIn("also matched", reply)

    def test_an_error_comes_back_as_the_script_wrote_it(self):
        reply = self.run_ride("", stderr="no address given", returncode=1)
        self.assertIn("no address given", reply)
        self.assertNotIn("nothing is booked", reply)

    def test_a_hang_is_reported_rather_than_waited_out(self):
        with unittest.mock.patch.object(
                d.subprocess, "run",
                side_effect=d.subprocess.TimeoutExpired("ride", d.RIDE_TIMEOUT)):
            self.assertIn("gave up waiting", d.run_ride("home to Union"))

    def test_nothing_runs_at_all_for_a_help_request(self):
        with unittest.mock.patch.object(d.subprocess, "run") as run:
            for ask in ("", "help", "--help", "?"):
                self.assertIn("r: where", d.run_ride(ask))
            run.assert_not_called()

    def test_the_help_page_says_what_home_means_and_what_is_not_booked(self):
        self.assertIn("home", d.RIDE_HELP)
        self.assertIn("nothing is booked", d.RIDE_HELP)

    def test_no_model_is_reached_for_on_this_lane(self):
        with unittest.mock.patch.object(d.subprocess, "run",
                                        return_value=Proc(TRIP)) as run:
            d.run_ride("home to Union")
        self.assertEqual(run.call_args[0][0][1], d.RIDE_SCRIPT)


if __name__ == "__main__":
    unittest.main()
