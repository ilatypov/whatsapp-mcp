"""Tests for wa_watcher_common.GRANT_TOOLS and tools_for_grants -- the
capability table a roster chat's `grants` field (friends.py) will one day be
checked against.

Plain unittest, no third-party dependency. Run with:
    python3 -m unittest discover -s tests
from the repo root.

This landing wires nothing to it -- no watcher reads GRANT_TOOLS yet -- so
what is pinned here is the table itself: the tool strings match what
family_ai_watcher.py already grants over and above the friend watcher, the
mapping dedupes and stays ordered, an unknown name is refused rather than
silently dropped, and "attach" is a real, known capability that happens to
grant no tool.
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import family_ai_watcher  # noqa: E402
import wa_watcher_common as common  # noqa: E402


class GrantTableTests(unittest.TestCase):
    def test_calendar_matches_family_watcher_verbatim(self):
        self.assertEqual(common.GRANT_TOOLS["calendar"],
                          family_ai_watcher.CALENDAR_TOOLS)

    def test_ticketmaster_matches_family_watcher_verbatim(self):
        self.assertEqual(common.GRANT_TOOLS["ticketmaster"],
                          family_ai_watcher.TICKETMASTER_TOOLS)

    def test_mail_matches_the_shared_mail_tools(self):
        self.assertEqual(common.GRANT_TOOLS["mail"], common.MAIL_TOOLS)

    def test_history_matches_family_watchers_lookup_grant(self):
        self.assertEqual(
            common.GRANT_TOOLS["history"],
            [f"Bash(python3 {family_ai_watcher.LOOKUP_SCRIPT} *)"])

    def test_attach_is_a_known_capability_with_no_tool(self):
        # "attach" must be *in* the table (a real capability) even though it
        # maps to nothing -- that is what lets tools_for_grants tell it
        # apart from a name the table has never heard of.
        self.assertIn("attach", common.GRANT_TOOLS)
        self.assertEqual(common.GRANT_TOOLS["attach"], [])


class ToolsForGrantsTests(unittest.TestCase):
    def test_one_grant_returns_its_own_tools(self):
        self.assertEqual(common.tools_for_grants(["ticketmaster"]),
                          common.GRANT_TOOLS["ticketmaster"])

    def test_several_grants_concatenate_in_order(self):
        out = common.tools_for_grants(["ticketmaster", "history"])
        self.assertEqual(out, common.GRANT_TOOLS["ticketmaster"]
                          + common.GRANT_TOOLS["history"])

    def test_a_repeated_tool_across_grants_appears_once_at_first_position(self):
        # mail-attach's Bash string only lives in "mail" today, so borrow a
        # grant against itself to prove the dedup rather than assume a
        # future overlap between two real grants.
        out = common.tools_for_grants(["mail", "mail"])
        self.assertEqual(out, common.GRANT_TOOLS["mail"])
        self.assertEqual(len(out), len(set(out)))

    def test_attach_contributes_no_tool_but_does_not_error(self):
        out = common.tools_for_grants(["calendar", "attach"])
        self.assertEqual(out, common.GRANT_TOOLS["calendar"])

    def test_empty_list_is_the_empty_grant(self):
        self.assertEqual(common.tools_for_grants([]), [])

    def test_unknown_name_is_refused_not_silently_dropped(self):
        with self.assertRaises(ValueError):
            common.tools_for_grants(["not-a-real-capability"])

    def test_unknown_name_among_known_ones_still_refuses(self):
        with self.assertRaises(ValueError):
            common.tools_for_grants(["calendar", "bogus", "mail"])


if __name__ == "__main__":
    unittest.main()
