"""The schedule of a sweep: the groups, `ktest plan`, and real parallel runs against the fake nodes."""

import os
import pathlib
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from typing import override

from click.testing import CliRunner
from fake.cluster import Cluster

from ktest._scenario import Scenario
from ktest.engine.cli import main
from ktest.engine.schedule import Item, groups

# Each test writes <dir>/<name>, then waits up to {wait} s for the file of the other test.
# Thus both pass only if they run at the same time.
MEET = """import os, time
from ktest import Test, scenario

@scenario({decorator})
def {name}(t: Test) -> None:
    open(os.path.join({dir!r}, "{name}"), "w").close()
    end = time.monotonic() + {wait}
    while not os.path.exists(os.path.join({dir!r}, "{other}")) and time.monotonic() < end:
        time.sleep(0.1)
    t.check("the other run ran at the same time", os.path.exists(os.path.join({dir!r}, "{other}")))
"""


def item(name: str, parallel: bool) -> Item:
    return Item(f"/s/{name}.py", Scenario(lambda t: None, name, None, parallel), {})


class GroupsTest(unittest.TestCase):
    def test_parallel_scenarios_are_one_group_at_the_place_of_the_first(self) -> None:
        items = [item("a", False), item("b", True), item("c", False), item("d", True), item("e", True)]
        self.assertEqual(groups(items, 4), [[0], [1, 3, 4], [2]])

    def test_one_job_runs_each_scenario_alone_in_order(self) -> None:
        items = [item("a", True), item("b", False), item("c", True)]
        self.assertEqual(groups(items, 1), [[0], [1], [2]])

    def test_without_parallel_scenarios_each_runs_alone(self) -> None:
        self.assertEqual(groups([item("a", False), item("b", False)], 4), [[0], [1]])


class PlanTest(unittest.TestCase):
    def test_plan_shows_alone_and_together(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            for name, decorator in (("a", "parallel=True"), ("b", ""), ("c", "parallel=True")):
                pathlib.Path(d, f"{name}.py").write_text(
                    MEET.format(name=name, other="x", dir=d, decorator=decorator, wait=0), encoding="utf-8"
                )
            res = CliRunner().invoke(main, ["plan", d, "--jobs", "4"])
            self.assertEqual(res.exit_code, 0, res.output)
            self.assertEqual(res.output, "[a, c]\nb\n")


class ParallelRunTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.cluster = Cluster(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self.cluster.close)
        self.dir = self.cluster.root / "scenarios"
        self.dir.mkdir()

    def sweep(self, decorator: str, wait: int, *flags: str) -> tuple[int, str]:
        for name, other in (("one", "two"), ("two", "one")):
            (self.dir / f"{name}.py").write_text(
                MEET.format(name=name, other=other, dir=str(self.cluster.root), decorator=decorator, wait=wait),
                encoding="utf-8",
            )
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "ktest.engine",
                "run",
                str(self.dir),
                "--site",
                str(self.cluster.root / "site.yaml"),
                *flags,
            ],
            capture_output=True,
            text=True,
            timeout=180,
            env=dict(os.environ, **self.cluster.env()),
            check=False,
        )
        return proc.returncode, proc.stdout + proc.stderr

    def test_parallel_scenarios_run_at_the_same_time(self) -> None:
        code, output = self.sweep("parallel=True", 20, "--jobs", "2")
        self.assertEqual(code, 0, output)
        self.assertIn("together: 2 runs", output)
        self.assertRegex(output, r"the order of the runs .*:\n  \[\w+, \w+\]\n")
        # Each run writes its full output in a block, as a serial run does.
        headers = re.findall(r"(?m)^━━ \[(\d)/2\] ", output)
        self.assertEqual(headers, ["1", "2"], output)  # in the order of the runs
        self.assertEqual(output.count("[results]"), 2, output)

    def test_the_numbers_follow_the_run_order(self) -> None:
        # a and c run together first (at the place of a), then b: the numbers are 1, 2, 3 in that order.
        for name, decorator in (("a", "parallel=True"), ("b", ""), ("c", "parallel=True")):
            (self.dir / f"{name}.py").write_text(
                f"from ktest import scenario\n\n\n@scenario({decorator})\ndef {name}(t):\n    t.check('ok', True)\n",
                encoding="utf-8",
            )
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "ktest.engine",
                "run",
                str(self.dir),
                "--site",
                str(self.cluster.root / "site.yaml"),
            ],
            capture_output=True,
            text=True,
            timeout=180,
            env=dict(os.environ, **self.cluster.env()),
            check=False,
        )
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        headers = re.findall(r"(?m)^━━ \[(\d)/3\] \S*?(\w)\.py", output)
        self.assertEqual(headers, [("1", "a"), ("2", "c"), ("3", "b")], output)

    def test_serial_scenarios_run_one_after_the_other(self) -> None:
        code, output = self.sweep("", 2, "--jobs", "2")
        self.assertEqual(code, 1, output)  # the first test waits for the second test, and the wait times out
        self.assertNotIn("━━ together", output)

    def test_an_interrupt_stops_each_run_of_the_group_and_its_finally_runs(self) -> None:
        for name in ("one", "two"):
            (self.dir / f"{name}.py").write_text(HANG.format(name=name), encoding="utf-8")
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "ktest.engine",
                "run",
                str(self.dir),
                "--site",
                str(self.cluster.root / "site.yaml"),
                "--jobs",
                "2",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=dict(os.environ, **self.cluster.env()),
        )
        markers = [self.cluster.node_file("a", name) for name in ("one", "two")]
        deadline = time.monotonic() + 60
        while not all(m.exists() for m in markers) and time.monotonic() < deadline:
            time.sleep(0.1)
        time.sleep(0.5)  # both tests now run their loop
        proc.send_signal(signal.SIGINT)
        output, _ = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 3, output)
        self.assertIn("sweep interrupted", output)
        self.assertFalse([m for m in markers if m.exists()], output)


# A test that makes a marker on node a, then loops until a signal stops it. Its finally removes the marker.
HANG = """from ktest import Test, scenario

@scenario(parallel=True)
def {name}(t: Test) -> None:
    t.node("a").run("touch $KTEST_FAKE_NODE/{name}")
    try:
        while True:
            t.node("a").run("sleep 1")
    finally:
        t.node("a").run("rm -f $KTEST_FAKE_NODE/{name}")
"""

if __name__ == "__main__":
    unittest.main()
