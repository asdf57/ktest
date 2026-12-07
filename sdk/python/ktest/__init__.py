"""ktest scenario SDK.

Generic building blocks beyond `t` (README "Sharing code between tests"):
ktest.reboots (a measured reboot), ktest.toggles (PlayToggle), ktest.workloads
(churn), ktest.pods (delete_and_time), ktest.timing (after_new_boot),
ktest.kube_proxy (programmed), ktest.health (recipes); on a node: at_boot,
run_script; on t: note, settings, background, wait.new_boot / wait.file.

A scenario is one decorated function in a Python file:

    from ktest import Test, param, scenario

    @scenario(requires=["node.exec"], params={"count": param(int, 3)})
    def my_test(t: Test, count: int) -> None:
        for node in t.nodes:
            res = node.read("uname -r")
            t.check(f"{node.name} answers", res.ok)

Run it with `./ktest run my_test.py --set count=5`.
"""

from ._api import (
    Background,
    Boot,
    BootCommand,
    BootTimeline,
    CommandFailed,
    Duration,
    Handle,
    Journal,
    JournalEntry,
    Node,
    NodeGroup,
    Observation,
    Pod,
    Result,
    Segment,
    Test,
    Unit,
    WaitResult,
    WaitTimeout,
    seconds,
)
from ._rpc import JSON, Cancelled, GuardRefused, KtestError
from ._scenario import MISSING, Param, Scenario, param, scenario
from .toggles import PlayToggle

__all__ = [
    "JSON",
    "MISSING",
    "Background",
    "Boot",
    "BootCommand",
    "BootTimeline",
    "Cancelled",
    "CommandFailed",
    "Duration",
    "GuardRefused",
    "Handle",
    "Journal",
    "JournalEntry",
    "KtestError",
    "Node",
    "NodeGroup",
    "Observation",
    "Param",
    "PlayToggle",
    "Pod",
    "Result",
    "Scenario",
    "Segment",
    "Test",
    "Unit",
    "WaitResult",
    "WaitTimeout",
    "param",
    "scenario",
    "seconds",
]
