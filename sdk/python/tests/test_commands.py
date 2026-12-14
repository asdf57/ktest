"""Each ktest command, as a user runs it: a process against the fake cluster (fake/cluster.py).

A unit test of the parts does not find a bug in the command itself, for example a wrong call in its
click function. Thus each command must have a test here. test_each_command_has_a_test makes sure."""

import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from typing import override

import click

from fake.cluster import Cluster

from ktest.engine.cli import main

METRIC = "from ktest import Test, scenario\n\n@scenario\ndef s(t: Test) -> None:\n    t.metric('x', 1.0)\n"

# The commands that this file tests. Add a test and its command here for each new command.
TESTED = {"compare", "describe", "doctor", "init", "ls", "ls-inv", "plan", "run", "uptime"}


class CommandTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cluster = Cluster(str(self.root))
        self.addCleanup(self.cluster.close)
        self.site = str(self.root / "site.yaml")
        (self.root / "s.py").write_text(METRIC)

    def ktest(self, *args: str) -> str:
        """Run the ktest command in the root directory. Fail the test if its exit code is not 0."""
        proc = subprocess.run(
            [sys.executable, "-m", "ktest.engine", *args],
            capture_output=True,
            text=True,
            check=False,
            cwd=self.root,
            env=dict(os.environ, **self.cluster.env()),
            stdin=subprocess.DEVNULL,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, f"ktest {' '.join(args)}:\n{proc.stdout}{proc.stderr}")
        return proc.stdout

    def test_each_command_has_a_test(self) -> None:
        ctx = click.Context(main)
        names = main.list_commands(ctx)
        commands = {n for n in names if (cmd := main.get_command(ctx, n)) is not None and not cmd.hidden}
        self.assertEqual(commands, TESTED, "a command has no test in test_commands.py, or TESTED is old")

    def test_init_writes_a_site_that_works_in_another_directory(self) -> None:
        (self.root / "id").write_text("")
        (self.root / "hosts.yaml").write_text("all:\n  hosts:\n    a: {ansible_host: a}\n    b: {ansible_host: b}\n")
        (self.root / "out").mkdir()
        # Relative paths, and a site file in another directory: the paths must still work.
        self.ktest(
            "init",
            "--site",
            "out/site.yaml",
            "--kubeconfig",
            "kubeconfig",
            "--identity",
            "id",
            "--from-ansible-inventory",
            "hosts.yaml",
        )
        self.assertIn(f"kubeconfig: {self.root / 'kubeconfig'}", (self.root / "out" / "site.yaml").read_text())
        out = self.ktest("doctor", "--site", "out/site.yaml")
        self.assertRegex(out, r"(?m)^a +a +ok")

    def test_doctor_checks_each_node(self) -> None:
        out = self.ktest("doctor", "--site", self.site)
        self.assertRegex(out, r"(?m)^a +a +ok")
        self.assertRegex(out, r"(?m)^b +b +ok")

    def test_uptime_shows_each_node(self) -> None:
        out = self.ktest("uptime", "--site", self.site)
        self.assertRegex(out, r"(?m)^a +up ")

    def test_ls_inv_shows_each_name_of_each_node(self) -> None:
        out = self.ktest("ls-inv", "--site", self.site)
        self.assertRegex(out, r"(?m)^NAME +INVENTORY +ADDRESS +CLUSTER +GROUPS$")
        self.assertRegex(out, r"(?m)^a +a +\S+ +(yes|no) ")

    def test_run_and_compare_a_sweep(self) -> None:
        out = self.ktest("run", "s.py", "--site", self.site, "--repeat", "2")
        self.assertIn("sweep done", out)
        sweep = next((self.root / "runs").glob("sweep-*"))
        out = self.ktest("compare", str(sweep))
        self.assertRegex(out, r"x +median 1\.0 .*n=2")

    def test_a_test_name_selects_its_file(self) -> None:
        self.assertEqual(self.ktest("plan", "cordon", "pods").split(), ["cordon", "pods"])
        self.assertIn('"name": "cordon"', self.ktest("describe", "--json", "cordon"))
        for flag in ("--help", "-h"):
            self.assertIn("Does a cordoned node get no new pods", self.ktest("run", "cordon", flag))
        self.assertIn("Run tests. A path is", self.ktest("run", "--help"))
        help_text = self.ktest("describe", "cordon")
        self.assertIn("Does a cordoned node get no new pods", help_text)
        self.assertRegex(help_text, r"Params:\n  nodes  str, default \"\"  the nodes to cordon")
        many = self.ktest("run", "cordon", "pods", "-h")
        self.assertEqual(many.count("━━ "), 2, many)  # each test starts with its own line
        proc = subprocess.run(
            [sys.executable, "-m", "ktest.engine", "plan", "no_such_test"], capture_output=True, text=True, check=False
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("no test has this name", proc.stderr + proc.stdout)

    def test_plan_ls_and_describe(self) -> None:
        self.assertEqual(self.ktest("plan", "s.py").split(), ["s"])
        self.assertIn("s.py", self.ktest("ls", "."))
        self.assertEqual(self.ktest("ls", ".", "--full").split(), ["s", str(self.root / "s.py")])
        self.assertIn('"name": "s"', self.ktest("describe", "--json", "s.py"))


if __name__ == "__main__":
    unittest.main()
