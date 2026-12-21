import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from typing import Any, assert_type
from unittest import mock

import ktest_api

from ktest import CniExecSummary, KubeProxySummary, LockSummary, PressureSummary, ProcsSummary, Summaries
from ktest.observe import Observation, Observer, Segment, _read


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
            observer._start(obs, node)  # noqa: SLF001  # the unit under test
        script, unit = node.calls[-1]
        self.assertIn("deadline=$(( $(date +%s) + 60 ))", script)
        self.assertIn("--until=$deadline", script)
        self.assertNotIn("RuntimeMaxSec", unit)


def observation() -> Observation:
    t: Any = SimpleNamespace(name="obs_test", log=lambda _: None)
    return Observation(1, ["xtables_lock", "pressure"], 60.0, Observer(t))


def segment(seq: int, summaries: Summaries) -> Segment:
    return Segment(seq, f"boot{seq}", False, 0.0, 0.0, "series", summaries, {})


class Summary(unittest.TestCase):
    def test_the_type_follows_the_sampler(self) -> None:
        obs = observation()
        assert_type(obs.summary("xtables_lock", "node1"), LockSummary)
        assert_type(obs.summary("cni_exec", "node1"), CniExecSummary)
        assert_type(obs.summary("procs", "node1"), ProcsSummary)
        assert_type(obs.summary("pressure", "node1"), PressureSummary)
        assert_type(obs.summary("kube_proxy", "node1"), KubeProxySummary)
        self.assertIsInstance(obs.summary("kube_proxy", "node1"), KubeProxySummary)

    def test_no_data_gives_an_empty_summary(self) -> None:
        lock = observation().summary("xtables_lock", "node1")
        self.assertEqual((lock.records, lock.window, lock.max_waiters, lock.raw), (0, None, 0, {}))

    def test_the_latest_boot(self) -> None:
        obs = observation()
        obs.segments["node1"] = [
            segment(1, Summaries.from_raw({"xtables_lock": {"records": 5, "max_waiters": 1}})),
            segment(2, Summaries.from_raw({"xtables_lock": {"records": 7, "max_waiters": 3}})),
        ]
        lock = obs.summary("xtables_lock", "node1")
        self.assertEqual((lock.records, lock.max_waiters), (7, 3))
        self.assertEqual(obs.segments["node1"][0].summaries.xtables_lock.max_waiters, 1)

    def test_an_unknown_sampler_raises(self) -> None:
        obs: Any = observation()
        with self.assertRaises(ktest_api.Error):
            obs.summary("locks", "node1")


class Read(unittest.TestCase):
    def test_the_segment_has_the_typed_summaries(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as f:
                json.dump({"boot_id": "b1", "started": 1.0, "stopped": 9.0}, f)
            with open(os.path.join(d, "pressure.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"t": 1.0, "load1": 0.5}) + "\n" + json.dumps({"t": 2.0, "load1": 1.5}) + "\n")
            seg = segment(1, Summaries.from_raw({}))
            _read(seg, d, ["pressure", "xtables_lock"])
        self.assertEqual(seg.boot_id, "b1")
        self.assertEqual(seg.summaries.pressure.records, 2)
        self.assertEqual(seg.summaries.pressure.max, {"load1": 1.5})
        self.assertEqual(seg.summaries.xtables_lock.records, 0)
        self.assertEqual(sorted(seg.summaries.raw), ["pressure"])


if __name__ == "__main__":
    unittest.main()
