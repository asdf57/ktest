"""The ktest command line: the built-in commands and the commands in cmd/."""

import os
import unittest

import click

from click.testing import CliRunner

from ktest._scenario import MISSING
from ktest.engine.cli import main, scenario_files
from ktest.engine.core import describe, paint

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


class CommandsTest(unittest.TestCase):

    def test_the_list_has_the_commands_in_cmd(self) -> None:
        res = CliRunner().invoke(main, ["--help"])
        self.assertEqual(res.exit_code, 0, res.output)
        self.assertIn("run ", res.output)
        self.assertIn("uptime ", res.output)

    def test_a_command_in_cmd_gets_site_and_yes(self) -> None:
        res = CliRunner().invoke(main, ["uptime", "--help"])
        self.assertEqual(res.exit_code, 0, res.output)
        for word in ("[NODES]...", "--site", "--yes"):
            self.assertIn(word, res.output)

    def test_an_error_is_one_line_and_code_2(self) -> None:
        res = CliRunner().invoke(main, ["uptime", "--site", "/nonexistent/site.yaml"])
        self.assertEqual(res.exit_code, 2, res.output)
        self.assertTrue(res.output.startswith("ktest: "), res.output)
        self.assertEqual(len(res.output.strip().splitlines()), 1, res.output)

    def test_colors_do_not_change_the_text(self) -> None:
        text = "10:00:00 == a step\n10:00:00 check fail: x\n\n  ok   y [node]\nfailed  (runs/z)\n"
        self.assertNotEqual(paint(text), text)
        self.assertEqual(click.unstyle(paint(text)), text)

    def test_a_directory_gives_the_scenario_files_and_not_lib(self) -> None:
        files = [os.path.relpath(f, REPO) for f in scenario_files((os.path.join(REPO, "scenarios"), ))]
        self.assertEqual(files[0], "scenarios/cluster/cordon.py")  # the order: sorted, by directory
        self.assertIn("scenarios/flannel/trial.py", files)
        self.assertFalse([f for f in files if "/lib/" in f], files)

    def test_the_cluster_scenarios_have_no_required_params(self) -> None:
        for path in scenario_files((os.path.join(REPO, "scenarios", "cluster"), )):
            required = [name for name, p in describe(path).params.items() if p.default is MISSING]
            self.assertEqual(required, [], f"{path}: tests in cluster/ select their nodes, so they take no params")


if __name__ == "__main__":
    unittest.main()
