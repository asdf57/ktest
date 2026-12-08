"""Real `ktest run`s against two fake nodes (fake/cluster.py): what only shows in a whole run."""

import tempfile
import unittest
from typing import override

from fake.cluster import Cluster

HEADER = "from ktest import GuardRefused, Test, scenario\n\n@scenario\ndef s(t: Test) -> None:\n"


def body(*lines: str) -> str:
    return HEADER + "".join(f"    {line}\n" for line in lines)


TOUCH_MARKER = 't.node("a").exec("touch $KTEST_FAKE_NODE/marker", undo="rm -f $KTEST_FAKE_NODE/marker")'

ACTIONS = """
from ktest import Node, Test, action

@action(reboots=True, timeout="60s")
def power_cycle(t: Test, node: Node) -> None:
    # What a BMC would do, from the runner: the node goes away and comes back with a new boot ID.
    t.shell(f"cd $KTEST_FAKE_NODES/{node.name}; touch down; (sleep 1; echo boot-cold > boot_id; rm down) >/dev/null 2>&1 &", check=True)

@action
def bmc_name(t: Test, node: Node) -> str:
    return node.name + "-bmc"
"""


class RunTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.cluster = Cluster(self.enterContext(tempfile.TemporaryDirectory()), actions=ACTIONS)
        self.addCleanup(self.cluster.close)
        self.marker = self.cluster.node_file("a", "marker")

    def test_a_change_is_undone_when_the_run_passes(self) -> None:
        run = self.cluster.run(body(TOUCH_MARKER, 't.check("marker made", t.node("a").read("test -e $KTEST_FAKE_NODE/marker").ok)'))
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

    def test_an_undo_that_fails_leaves_cleanup_incomplete(self) -> None:
        run = self.cluster.run(body('t.node("a").exec("true", undo="exit 1")'))
        self.assertEqual(run.code, 3, run.output)
        self.assertEqual(run.verdicts().str("status"), "cleanup-incomplete")

    def test_dry_run_reads_but_does_not_change(self) -> None:
        run = self.cluster.run(body(TOUCH_MARKER, 't.check("read ran", t.node("a").read("cat $KTEST_FAKE_NODE/boot_id").stdout == "boot-1\\n")'),
                               "--dry-run")
        self.assertEqual(run.code, 0, run.output)
        self.assertEqual(run.checks(), {"read ran": "pass"})
        self.assertFalse(self.marker.exists())

    def test_collect_saves_command_output_in_the_run_dir(self) -> None:
        run = self.cluster.run(body('t.node("a").collect("hello.txt", "echo hello")'))
        self.assertEqual((run.dir / "collect" / "a" / "hello.txt").read_text(), "hello\n")

    def test_params_reach_the_scenario(self) -> None:
        source = ("from ktest import Test, scenario\n\n@scenario(params={'loops': 1})\n"
                  "def s(t: Test, loops: int) -> None:\n    t.check('loops is 40', loops == 40)\n")
        self.assertEqual(self.cluster.run(source, "--set", "loops=40").checks(), {"loops is 40": "pass"})

    def test_reboot(self) -> None:
        run = self.cluster.run(body(
            'a, b = t.node("a"), t.node("b")',
            'boot = a.reboot(timeout="60s")',
            't.check("new boot ID", boot.old_boot_id == "boot-1" and boot.new_boot_id not in ("", "boot-1"))',
            't.check("answers after the reboot", a.boot_id() == boot.new_boot_id)',
            "try:",
            '    b.reboot(timeout="60s")',
            '    t.check("a second node is refused", False)',
            "except GuardRefused as e:",
            '    t.check("a second node is refused", "max_disrupted" in str(e))',
        ))
        self.assertEqual(run.code, 0, run.output)
        self.assertEqual(set(run.checks().values()), {"pass"}, run.checks())
        for event in ("reboot.issued", "node.unreachable", "node.booted"):
            self.assertIn(event, run.timeline())

    def test_site_actions(self) -> None:
        run = self.cluster.run(body(
            'a = t.node("a")',
            't.check("an action returns its value", a.action("bmc_name") == "a-bmc")',
            'boot = a.reboot(via="power_cycle")',
            't.check("a reboot action waits for the new boot", boot.new_boot_id == "boot-cold")',
        ))
        self.assertEqual(run.code, 0, run.output)
        self.assertEqual(set(run.checks().values()), {"pass"}, run.checks())


if __name__ == "__main__":
    unittest.main()
