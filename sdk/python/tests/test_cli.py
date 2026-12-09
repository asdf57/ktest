"""The ktest command line: the built-in commands and the commands in cmd/."""

import unittest

import click

from click.testing import CliRunner

from ktest.engine.cli import main
from ktest.engine.core import paint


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


if __name__ == "__main__":
    unittest.main()
