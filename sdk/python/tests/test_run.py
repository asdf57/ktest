"""Real `ktest run` commands against two fake nodes (fake/cluster.py): the behavior that shows only in a whole run."""

import os
import signal
import tempfile
import time
import unittest
from typing import override

from fake.cluster import Cluster

HEADER = "from ktest import Test, scenario\n\n@scenario\ndef s(t: Test) -> None:\n"


def body(*lines: str) -> str:
    return HEADER + "".join(f"    {line}\n" for line in lines)


TOUCH_MARKER = 't.node("a").run("touch $KTEST_FAKE_NODE/marker")'
RM_MARKER = 't.node("a").run("rm -f $KTEST_FAKE_NODE/marker")'

# A reboot command on this machine, as from a BMC: the node goes away, then comes back with a new
# boot ID.
REBOOT = "cd $KTEST_FAKE_NODES/$KTEST_NODE; touch down; (sleep 1; echo boot-cold > boot_id; rm down) >/dev/null 2>&1 &"


class RunTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.cluster = Cluster(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self.cluster.close)
        self.marker = self.cluster.node_file("a", "marker")

    def test_ktest_undoes_nothing(self) -> None:
        run = self.cluster.run(body(TOUCH_MARKER))
        self.assertEqual(run.code, 0, run.output)
        self.assertTrue(self.marker.exists())
        self.assertFalse((run.dir / "undo.jsonl").exists())

    def test_a_finally_cleans_up_when_the_test_crashes(self) -> None:
        run = self.cluster.run(
            body(TOUCH_MARKER, "try:", '    raise RuntimeError("boom")', "finally:", f"    {RM_MARKER}")
        )
        self.assertEqual(run.code, 3, run.output)
        self.assertEqual(run.verdicts()["status"], "stopped")
        self.assertFalse(run.verdicts().get("completed"))
        self.assertIn("boom", run.output)
        self.assertIn("STOPPED: the test stopped before its end", run.output)
        self.assertFalse(self.marker.exists())

    def test_a_test_that_cannot_load_does_not_start(self) -> None:
        run = self.cluster.run("this is not python\n")
        self.assertEqual(run.code, 2, run.output)  # no run directory: the test did not start

    def test_a_failed_check_fails_the_run(self) -> None:
        run = self.cluster.run(body('t.check("one is two", 1 == 2)', 't.check("fine", True)'))
        self.assertEqual(run.code, 1, run.output)
        self.assertEqual(run.checks(), {"one is two": "fail", "fine": "pass"})

    def test_a_failed_check_shows_the_values_and_the_evidence(self) -> None:
        run = self.cluster.run(body('version = "v1"', 't.check("the version", version == "v2", evidence={"rc": 0})'))
        self.assertEqual(run.code, 1, run.output)
        for line in ("version == 'v2'", "version = 'v1'", 'evidence: {"rc": 0}'):
            self.assertIn(line, run.output)
        compared = run.verdicts()["checks"][0]["compared"]
        self.assertEqual(compared, {"expression": "version == 'v2'", "values": {"version": "'v1'"}})

    def test_collect_saves_command_output_in_the_run_dir(self) -> None:
        run = self.cluster.run(body('t.collect("a", "hello.txt", "echo hello")'))
        self.assertEqual((run.dir / "collect" / "a" / "hello.txt").read_text(), "hello\n")

    def test_params_reach_the_scenario(self) -> None:
        source = (
            "from ktest import Test, scenario\n\n@scenario(params={'loops': 1})\n"
            "def s(t: Test, loops: int) -> None:\n    t.check('loops is 40', loops == 40)\n"
        )
        self.assertEqual(self.cluster.run(source, "--set", "loops=40").checks(), {"loops is 40": "pass"})

    def test_reboot(self) -> None:
        run = self.cluster.run(
            body(
                'a, b = t.node("a"), t.node("b")',
                'boot = a.reboot(timeout="60s")',
                't.check("new boot ID", boot.old_boot_id == "boot-1" and boot.new_boot_id not in ("", "boot-1"))',
                't.check("answers after the reboot", a.boot_id() == boot.new_boot_id)',
                'second = b.reboot(timeout="60s")',  # no guard: the test decides
                't.check("a second node reboots", second.new_boot_id not in ("", "boot-1"))',
            )
        )
        self.assertEqual(run.code, 0, run.output)
        self.assertEqual(set(run.checks().values()), {"pass"}, run.checks())
        self.assertIn("rebooting a via ssh", run.output)
        self.assertIn("a is back with boot_id", run.output)

    def test_a_reboot_start_function(self) -> None:
        run = self.cluster.run(
            body(
                f'boot = t.node("a").reboot(via=lambda: t.shell({REBOOT!r}, env={{"KTEST_NODE": "a"}}))',
                't.check("waits for the new boot", boot.new_boot_id == "boot-cold")',
            )
        )
        self.assertEqual(run.code, 0, run.output)
        self.assertEqual(set(run.checks().values()), {"pass"}, run.checks())

    def test_after_new_boot_waits_for_a_reboot_when_the_node_is_not_in_the_api(self) -> None:
        run = self.cluster.run(
            body(
                "import os, pathlib, time",
                'marker = pathlib.Path(os.environ["KTEST_FAKE_NODES"], "a", "marker")',
                'a = t.node("a")',
                't.after_new_boot("mark", a, lambda: marker.touch())',
                'a.run("touch $KTEST_FAKE_NODE/in_api")',  # the node comes into the API with its old boot
                "time.sleep(3)",
                't.check("no action before the reboot", not marker.exists())',
                'a.reboot(timeout="60s")',
                't.wait.until(lambda: marker.exists() or None, timeout=30, interval=0.2, what="the action")',
            )
        )
        self.assertEqual(run.code, 0, run.output)
        self.assertEqual(set(run.checks().values()), {"pass"}, run.checks())

    def test_shell_runs_in_a_directory(self) -> None:
        (self.cluster.root / "tools").mkdir()
        site_dir = os.path.realpath(self.cluster.root)  # the directory of the site file
        run = self.cluster.run(
            body(
                "import os",
                f't.check("the site directory", os.path.realpath(t.shell("pwd").stdout.strip()) == {site_dir!r})',
                'here = os.path.realpath(t.shell("pwd", cwd="tools").stdout.strip())',
                f't.check("a relative directory", here == os.path.join({site_dir!r}, "tools"))',
                't.check("an absolute directory", t.shell("pwd", cwd="/").stdout.strip() == "/")',
                "import ktest_api",
                "try:",
                '    t.shell("true", cwd="nothing")',
                '    t.check("a missing directory is an error", False)',
                "except ktest_api.Error as e:",
                '    t.check("a missing directory is an error", "is not a directory" in str(e))',
            )
        )
        self.assertEqual(run.code, 0, run.output)
        self.assertEqual(set(run.checks().values()), {"pass"}, run.checks())

    def test_shell_streams_its_output_and_keeps_it(self) -> None:
        run = self.cluster.run(
            body(
                'res = t.shell("echo line one; echo line two >&2", stream=True)',
                't.check("the result keeps stdout", res.stdout == "line one\\n")',
                't.check("the result keeps stderr", res.stderr == "line two\\n")',
                't.shell("echo quiet")',
            )
        )
        self.assertEqual(run.code, 0, run.output)
        self.assertEqual(set(run.checks().values()), {"pass"}, run.checks())
        self.assertRegex(run.output, r"shell\| line one")
        self.assertRegex(run.output, r"shell\| line two")
        self.assertNotIn("quiet", run.output)  # without stream, the log does not show the output

    def test_an_empty_log_line_has_no_time(self) -> None:
        run = self.cluster.run(body('t.log("before")', 't.log("")', 't.log("after")'))
        self.assertEqual(run.code, 0, run.output)
        self.assertRegex(run.output, r"\d\d:\d\d:\d\d before\n\n\d\d:\d\d:\d\d after\n")

    def test_a_failed_start_fails_the_reboot(self) -> None:
        run = self.cluster.run(
            body(
                "from ktest_api import CommandFailed",
                "try:",
                '    t.node("a").reboot(via=lambda: t.shell("exit 1"))',
                '    t.check("exit code 1 fails", False)',
                "except CommandFailed:",
                '    t.check("exit code 1 fails", True)',
            )
        )
        self.assertEqual(run.code, 0, run.output)
        self.assertEqual(set(run.checks().values()), {"pass"}, run.checks())
        self.assertIn("<lambda> (boot_id boot-1)", run.output)

    def wait_for_marker(self) -> None:
        deadline = time.monotonic() + 30
        while not self.marker.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        time.sleep(0.5)  # the test now runs its next line

    def test_the_first_interrupt_stops_the_call_and_the_finally_runs(self) -> None:
        proc = self.cluster.start(
            body(
                TOUCH_MARKER,
                'print("marker made")',
                "try:",
                '    t.node("a").run("sleep 2; touch $KTEST_FAKE_NODE/done")',
                '    t.node("a").run("touch $KTEST_FAKE_NODE/never")',
                "finally:",
                f"    {RM_MARKER}",
            )
        )
        self.wait_for_marker()
        proc.send_signal(signal.SIGINT)
        run = self.cluster.finish(proc)
        self.assertEqual(run.code, 3, run.output)
        self.assertIn("interrupted", run.output)
        self.assertIn("scenario| marker made", (run.dir / "log.txt").read_text(encoding="utf-8"))
        self.assertFalse(self.cluster.node_file("a", "done").exists())  # the running call was killed
        self.assertFalse(self.cluster.node_file("a", "never").exists())  # the next call did not run
        self.assertFalse(self.marker.exists())  # the finally ran its call

    def test_an_interrupt_stops_python_code_at_once(self) -> None:
        proc = self.cluster.start(
            body(TOUCH_MARKER, "import time", "try:", "    time.sleep(600)", "finally:", f"    {RM_MARKER}")
        )
        self.wait_for_marker()
        started = time.monotonic()
        proc.send_signal(signal.SIGINT)
        run = self.cluster.finish(proc)
        self.assertLess(time.monotonic() - started, 15, run.output)
        self.assertEqual(run.code, 3, run.output)
        self.assertFalse(self.marker.exists())

    def test_a_second_interrupt_stops_the_finally(self) -> None:
        proc = self.cluster.start(
            body(
                TOUCH_MARKER,
                "try:",
                '    t.node("a").run("sleep 600")',
                "finally:",
                '    t.node("a").run("sleep 600")',
                f"    {RM_MARKER}",
            )
        )
        self.wait_for_marker()
        started = time.monotonic()
        proc.send_signal(signal.SIGINT)
        time.sleep(1)  # the first signal stops the test; its finally runs a long call; the second ends it
        proc.send_signal(signal.SIGINT)
        run = self.cluster.finish(proc)
        self.assertLess(time.monotonic() - started, 15, run.output)
        self.assertEqual(run.code, 3, run.output)
        self.assertIn("the finally blocks and the collectors stop now", run.output)
        self.assertTrue(self.marker.exists())  # the call in the finally raised Cancelled

    def test_a_third_interrupt_stops_at_once(self) -> None:
        # A test that catches each signal does not stop at the first two.
        proc = self.cluster.start(
            body(
                TOUCH_MARKER,
                "import time",
                "while True:",
                "    try:",
                "        time.sleep(600)",
                "    except BaseException:",
                "        pass",
            )
        )
        self.wait_for_marker()
        started = time.monotonic()
        for _ in range(3):
            proc.send_signal(signal.SIGINT)
            time.sleep(0.3)
        run = self.cluster.finish(proc)
        self.assertLess(time.monotonic() - started, 15, run.output)
        self.assertEqual(run.code, 128 + signal.SIGINT, run.output)
        self.assertIn("third signal: ktest stops now", run.output)


if __name__ == "__main__":
    unittest.main()
