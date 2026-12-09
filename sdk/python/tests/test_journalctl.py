"""The journalctl command that node.journal() runs: filters go to the node, not to Python."""

import datetime
import unittest

from ktest._api import CLOCK_MARGIN, journalctl_args


class JournalctlTest(unittest.TestCase):

    def test_filters_become_journalctl_args(self) -> None:
        cmd = journalctl_args(boot=-1,
                              units=["kubelet.service"],
                              identifiers=["kernel"],
                              priority="0..3",
                              grep="E\\d{4}",
                              fields={"_PID": "42"},
                              since="-5m",
                              until="2026-12-08 10:00:00")
        for arg in ("-b", "-1", "-u", "kubelet.service", "-t", "kernel", "-p", "0..3", "-g", "E\\d{4}",
                    "--case-sensitive=true", "_PID=42", "--since=-5m", "--until=2026-12-08 10:00:00"):
            self.assertIn(arg, cmd)

    def test_seconds_since_boot_become_a_wider_wall_clock_window(self) -> None:
        cmd = journalctl_args(since=10.0, until=20.0, boot_wall=1000.0)
        self.assertIn(f"--since=@{int(1010 - CLOCK_MARGIN)}", cmd)
        self.assertIn(f"--until=@{int(1020 + CLOCK_MARGIN)}", cmd)

    def test_a_datetime_becomes_unix_seconds(self) -> None:
        start = datetime.datetime(2026, 12, 8, 10, 0, 0, 500000, tzinfo=datetime.UTC)
        cmd = journalctl_args(since=start, until=start)
        self.assertIn(f"--since=@{int(start.timestamp())}", cmd)  # floor
        self.assertIn(f"--until=@{int(start.timestamp()) + 1}", cmd)  # ceil

    def test_all_boots(self) -> None:
        self.assertNotIn("-b", journalctl_args(boot=None))
        self.assertIn("-b", journalctl_args(boot=0))


if __name__ == "__main__":
    unittest.main()
