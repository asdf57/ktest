import unittest
from types import SimpleNamespace
from typing import Any
from unittest import mock

from ktest.observe import Observation, Observer


class FakeNode:
    """A node that records the commands and their stdin, and returns a boot ID."""

    name = "node1"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def run(self, cmd: str, stdin: str | bytes = "", **_: Any) -> SimpleNamespace:
        self.calls.append((cmd, stdin if isinstance(stdin, str) else stdin.decode()))
        return SimpleNamespace(ok=True, rc=0, stdout="boot1\n", stderr="")


class StartScript(unittest.TestCase):
    def test_the_agent_stops_at_the_deadline_of_the_node(self) -> None:
        t: Any = SimpleNamespace(name="obs_test", log=lambda _: None)
        observer = Observer(t)
        obs = Observation(1, ["procs"], 60.0, observer)
        node: Any = FakeNode()
        with mock.patch("ktest.observe.agent.install", return_value="/var/lib/ktest/obs_test/ktest-agent"):
            observer._start(obs, node)  # pylint: disable=protected-access
        script, unit = node.calls[-1]
        self.assertIn("deadline=$(( $(date +%s) + 60 ))", script)
        self.assertIn("--until=$deadline", script)
        self.assertNotIn("RuntimeMaxSec", unit)


if __name__ == "__main__":
    unittest.main()
