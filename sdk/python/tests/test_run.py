"""Real `ktest run` commands against two fake nodes (fake/cluster.py): the behavior that shows only in a whole run."""

import signal
import tempfile
import time
import unittest
from typing import override

from fake.cluster import Cluster

HEADER = ("from ktest_api import GuardRefused, reboot\nfrom ktest import Test, scenario\n\n"
          "@scenario\ndef s(t: Test) -> None:\n")


def body(*lines: str) -> str:
    return HEADER + "".join(f"    {line}\n" for line in lines)


TOUCH_MARKER = 't.node("a").run("touch $KTEST_FAKE_NODE/marker", undo="rm -f $KTEST_FAKE_NODE/marker")'

# A reboot command on this machine, as from a BMC: the node goes away, then comes back with a new
# boot ID.
REBOOT = "cd $KTEST_FAKE_NODES/$KTEST_NODE; touch down; (sleep 1; echo boot-cold > boot_id; rm down) >/dev/null 2>&1 &"


class RunTest(unittest.TestCase):

    @override
    def setUp(self) -> None:
        self.cluster = Cluster(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self.cluster.close)
        self.marker = self.cluster.node_file("a", "marker")

    def test_a_change_is_undone_when_the_run_passes(self) -> None:
        run = self.cluster.run(
            body(TOUCH_MARKER,
                 't.check("marker made", t.node("a").run("test -e $KTEST_FAKE_NODE/marker", check=False).ok)'))
        self.assertEqual(run.code, 0, run.output)
        self.assertEqual(run.checks(), {"marker made": "pass"})
        self.assertFalse(self.marker.exists())

    def test_a_change_is_undone_when_the_test_crashes(self) -> None:
        run = self.cluster.run(body(TOUCH_MARKER, 'raise RuntimeError("boom")'))
        self.assertEqual(run.code, 2, run.output)
        self.assertEqual(run.verdicts().str("status"), "error")
        self.assertIn("boom", run.output)
        self.assertFalse(self.marker.exists())

    def test_a_failed_check_fails_the_run(self) -> None:
        run = self.cluster.run(body('t.check("one is two", 1 == 2)', 't.check("fine", True)'))
        self.assertEqual(run.code, 1, run.output)
        self.assertEqual(run.checks(), {"one is two": "fail", "fine": "pass"})

    def test_a_failed_check_shows_the_values_and_the_evidence(self) -> None:
        run = self.cluster.run(body('version = "v1"', 't.check("the version", version == "v2", evidence={"rc": 0})'))
        self.assertEqual(run.code, 1, run.output)
        for line in ('version == \'v2\'', "version = 'v1'", 'evidence: {"rc": 0}'):
            self.assertIn(line, run.output)
        compared = run.verdicts().objs("checks")[0].obj("compared")
        self.assertEqual(compared, {"expression": "version == 'v2'", "values": {"version": "'v1'"}})

    def test_an_undo_that_fails_leaves_cleanup_incomplete(self) -> None:
        run = self.cluster.run(body('t.node("a").run("true", undo="exit 1")'))
        self.assertEqual(run.code, 3, run.output)
        self.assertEqual(run.verdicts().str("status"), "cleanup-incomplete")

    def test_collect_saves_command_output_in_the_run_dir(self) -> None:
        run = self.cluster.run(body('t.collect("a", "hello.txt", "echo hello")'))
        self.assertEqual((run.dir / "collect" / "a" / "hello.txt").read_text(), "hello\n")

    def test_params_reach_the_scenario(self) -> None:
        source = ("from ktest import Test, scenario\n\n@scenario(params={'loops': 1})\n"
                  "def s(t: Test, loops: int) -> None:\n    t.check('loops is 40', loops == 40)\n")
        self.assertEqual(self.cluster.run(source, "--set", "loops=40").checks(), {"loops is 40": "pass"})

    def test_reboot(self) -> None:
        run = self.cluster.run(
            body(
                'a, b = t.node("a"), t.node("b")',
                'boot = a.reboot(timeout="60s")',
                't.check("new boot ID", boot.old_boot_id == "boot-1" and boot.new_boot_id not in ("", "boot-1"))',
                't.check("answers after the reboot", a.boot_id() == boot.new_boot_id)',
                "try:",
                '    b.reboot(timeout="60s")',
                '    t.check("a second node is refused", False)',
                "except GuardRefused as e:",
                '    t.check("a second node is refused", "still disrupted" in str(e))',
            ))
        self.assertEqual(run.code, 0, run.output)
        self.assertEqual(set(run.checks().values()), {"pass"}, run.checks())
        for event in ("reboot.issued", "node.unreachable", "node.booted"):
            self.assertIn(event, run.timeline())

    def test_a_reboot_method(self) -> None:
        run = self.cluster.run(
            body(f'boot = t.node("a").reboot(via=reboot.Command({REBOOT!r}))',
                 't.check("waits for the new boot", boot.new_boot_id == "boot-cold")'))
        self.assertEqual(run.code, 0, run.output)
        self.assertEqual(set(run.checks().values()), {"pass"}, run.checks())

    def test_a_failed_reboot_method_fails_the_reboot(self) -> None:
        run = self.cluster.run(
            body(
                "from ktest_api import CommandFailed",
                "try:",
                '    t.node("a").reboot(via=reboot.Command("exit 1"))',
                '    t.check("exit code 1 fails", False)',
                "except CommandFailed:",
                '    t.check("exit code 1 fails", True)',
                "try:",
                '    t.node("a").reboot(via=reboot.IloColdBoot())',
                "except NotImplementedError:",
                '    t.check("the error of the reboot method comes back", True)',
            ))
        self.assertEqual(run.code, 0, run.output)
        self.assertEqual(set(run.checks().values()), {"pass"}, run.checks())
        self.assertIn("reboot.failed", run.timeline())

    def test_an_interrupt_stops_a_hung_scenario_and_undoes(self) -> None:
        proc = self.cluster.start(body(TOUCH_MARKER, 'print("marker made")', 't.node("a").run("sleep 600")'))
        deadline = time.monotonic() + 30
        while not self.marker.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        time.sleep(0.5)  # the test now runs "sleep 600"
        started = time.monotonic()
        proc.send_signal(signal.SIGINT)
        run = self.cluster.finish(proc)
        self.assertLess(time.monotonic() - started, 15, run.output)
        self.assertEqual(run.code, 2, run.output)
        self.assertIn("interrupted", run.output)
        self.assertIn("scenario| marker made", (run.dir / "log.txt").read_text(encoding="utf-8"))
        self.assertFalse(self.marker.exists())

    def test_a_second_interrupt_stops_the_undo_and_tells_how_to_recover(self) -> None:
        slow_undo = 't.node("a").run("touch $KTEST_FAKE_NODE/marker", undo="sleep 600; rm -f $KTEST_FAKE_NODE/marker")'
        proc = self.cluster.start(body(slow_undo, 't.node("a").run("sleep 600")'))
        deadline = time.monotonic() + 30
        while not self.marker.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        time.sleep(0.5)
        started = time.monotonic()
        proc.send_signal(signal.SIGINT)
        time.sleep(1)  # the second signal arrives while the undo runs
        proc.send_signal(signal.SIGINT)
        run = self.cluster.finish(proc)
        self.assertLess(time.monotonic() - started, 15, run.output)
        self.assertEqual(run.code, 3, run.output)
        self.assertIn("ktest recover", run.output)
        self.assertTrue(self.marker.exists())

    def test_a_third_interrupt_stops_at_once(self) -> None:
        # A thread that does not stop at a cancel (time.sleep) keeps the test in its NodeGroup.run.
        proc = self.cluster.start(
            body(TOUCH_MARKER, "import time", "from ktest_api import NodeGroup", 'print("marker made")',
                 'NodeGroup([t.node("a")]).run(lambda n: time.sleep(600))'))
        deadline = time.monotonic() + 30
        while not self.marker.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        time.sleep(0.5)
        started = time.monotonic()
        for _ in range(3):
            proc.send_signal(signal.SIGINT)
            time.sleep(0.3)
        run = self.cluster.finish(proc)
        self.assertLess(time.monotonic() - started, 15, run.output)
        self.assertEqual(run.code, 128 + signal.SIGINT, run.output)
        self.assertIn("third signal: ktest stops now. The undo is incomplete: ktest recover", run.output)
        self.assertTrue(self.marker.exists())  # no undo ran: ktest recover removes it


if __name__ == "__main__":
    unittest.main()
