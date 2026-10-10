"""watcher-units.sh: which watchers the installer and the log window see.

The filter exists because a retired watcher should keep neither a tmux pane nor
a default.target.wants symlink, while still being listed for restart-all.
"""

import subprocess
import unittest
from pathlib import Path

SYSTEMD = Path(__file__).resolve().parent.parent / "systemd"
SCRIPT = SYSTEMD / "watcher-units.sh"


def run(*args):
    return subprocess.run(
        [str(SCRIPT), *args], capture_output=True, text=True, check=True
    ).stdout.split()


class WatcherUnits(unittest.TestCase):
    def test_lists_every_watcher_by_default(self):
        units = run()
        self.assertIn("direct-session.service", units)
        self.assertIn("friend-ai.service", units)
        self.assertNotIn("whatsapp-mcp.service", units)

    def test_live_drops_the_retired_ones(self):
        live = run("--live")
        retired = [u for u in run() if u not in live]
        self.assertTrue(live, "every watcher cannot be retired")
        for unit in retired:
            text = (SYSTEMD / unit).read_text()
            self.assertIn("\n# retired\n", text, f"{unit} dropped without the marker")

    def test_family_watcher_is_retired(self):
        self.assertIn("family-ai.service", run())
        self.assertNotIn("family-ai.service", run("--live"))

    def test_unknown_flag_is_refused(self):
        done = subprocess.run([str(SCRIPT), "--nope"], capture_output=True, text=True)
        self.assertEqual(done.returncode, 2)
        self.assertEqual(done.stdout, "")

    def test_log_window_and_installer_ask_for_live(self):
        for name in ("whatsapp-logs.sh", "install.sh"):
            text = (SYSTEMD / name).read_text()
            self.assertIn("watcher-units.sh\" --live", text, name)


if __name__ == "__main__":
    unittest.main()
