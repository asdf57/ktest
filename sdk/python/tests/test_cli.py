"""The ktest command line: the built-in commands and the commands in cmd/."""

import json
import os
import unittest

import click

from click.testing import CliRunner

from ktest._scenario import MISSING
from ktest.engine.cli import main, scenario_files, scenario_names
from ktest.engine.core import describe, paint

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


class CommandsTest(unittest.TestCase):
    def test_the_list_has_the_commands_in_cmd(self) -> None:
        res = CliRunner().invoke(main, ["--help"])
        self.assertEqual(res.exit_code, 0, res.output)
        builtin, _, extra = res.output.partition("Custom:")
        self.assertIn("run ", builtin)
        self.assertIn("uptime ", extra)
        self.assertNotIn("run ", extra)

    def test_a_command_in_cmd_gets_site(self) -> None:
        res = CliRunner().invoke(main, ["uptime", "--help"])
        self.assertEqual(res.exit_code, 0, res.output)
        for word in ("[NODES]...", "--site"):
            self.assertIn(word, res.output)
        self.assertNotIn("--yes", res.output)

    def test_an_error_is_one_line_and_code_2(self) -> None:
        res = CliRunner().invoke(main, ["uptime", "--site", "/nonexistent/site.yaml"])
        self.assertEqual(res.exit_code, 2, res.output)
        self.assertTrue(res.output.startswith("ktest: "), res.output)
        self.assertEqual(len(res.output.strip().splitlines()), 1, res.output)

    def test_describe_gives_an_object_for_one_file_and_a_list_for_more(self) -> None:
        cluster = os.path.join(REPO, "scenarios", "cluster")
        one = CliRunner().invoke(main, ["describe", "--json", os.path.join(cluster, "smoke.py")])
        self.assertEqual(one.exit_code, 0, one.output)
        self.assertEqual(json.loads(one.output)["name"], "smoke")
        files = [os.path.join(cluster, "smoke.py"), os.path.join(cluster, "pods.py")]
        for args in (files, [cluster]):
            many = CliRunner().invoke(main, ["describe", "--json", *args])
            self.assertEqual(many.exit_code, 0, many.output)
            found = json.loads(many.output)
            self.assertIsInstance(found, list)
            self.assertTrue(all(item["path"].endswith(".py") and item["params"] is not None for item in found))

    def test_each_test_name_is_unique(self) -> None:
        names: dict[str, list[str]] = {}
        for f in scenario_files((os.path.join(REPO, "scenarios"),)):
            for name in scenario_names(f):
                names.setdefault(name, []).append(os.path.relpath(f, REPO))
        twice = {name: files for name, files in names.items() if len(files) > 1}
        self.assertEqual(twice, {}, "ktest run <name> cannot select a test whose name is not unique")

    def test_ls_gives_each_directory_and_indents_its_files(self) -> None:
        res = CliRunner().invoke(main, ["ls"])
        self.assertEqual(res.exit_code, 0, res.output)
        lines = res.output.splitlines()
        self.assertEqual(lines[0], "scenarios/cluster/")
        self.assertRegex(lines[1], r"^  cordon +cordon\.py +")
        self.assertIn("scenarios/portmap/", lines)

    def test_colors_do_not_change_the_text(self) -> None:
        text = "10:00:00 [a step]\n10:00:00 check fail: x\n\n  ok   y [node]\nfailed  (runs/z)\n"
        self.assertNotEqual(paint(text), text)
        self.assertEqual(click.unstyle(paint(text)), text)

    def test_a_directory_gives_the_scenario_files_and_not_lib(self) -> None:
        files = [os.path.relpath(f, REPO) for f in scenario_files((os.path.join(REPO, "scenarios"),))]
        self.assertEqual(files[0], "scenarios/cluster/cordon.py")  # the order: sorted, by directory
        self.assertIn("scenarios/flannel/trial.py", files)
        self.assertFalse([f for f in files if "/lib/" in f], files)

    def test_the_cluster_scenarios_have_no_required_params(self) -> None:
        for path in scenario_files((os.path.join(REPO, "scenarios", "cluster"),)):
            required = [name for name, p in describe(path).params.items() if p.default is MISSING]
            self.assertEqual(required, [], f"{path}: tests in cluster/ select their nodes, so they take no params")


if __name__ == "__main__":
    unittest.main()
