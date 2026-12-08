"""ktest scenario SDK.

Generic building blocks beyond `t` (README "Sharing code between tests"):
ktest.reboots (a measured reboot), ktest.toggles (PlayToggle), ktest.workloads
(churn), ktest.pods (delete_and_time), ktest.timing (after_new_boot),
ktest.kube_proxy (programmed), ktest.health (recipes), ktest.action (site
actions: node.reboot(via="cold_boot"), node.action(...)); on a node: file, has_file, pods,
k8s_object, at_boot, run_script; command results: .json(), .lines(); on t:
shell, note, settings, background, wait.new_boot / wait.file.

A scenario is one decorated function in a Python file:

    from ktest import Test, param, scenario

    @scenario(requires=["node.exec"], params={"count": param(int, 3)})
    def my_test(t: Test, count: int) -> None:
        for node in t.nodes:
            res = node.read("uname -r")
            t.check(f"{node.name} answers", res.ok)

Run it with `./ktest run my_test.py --set count=5`.

Everything is typed, with no Any. What ktest hands back as JSON (Kubernetes objects, command
output via .json(), inventory vars, sampler summaries) is a Json: a dict with typed reads along a
path that chain - pod.raw.str("spec", "nodeName", default=None), res.json().objs("items"). A
missing key or another type raises JSONError naming the path, unless a default is given.
"""

from ._api import (
    Action,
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
    action,
    seconds,
)
from ._json import JSON, Json, JSONError, JSONInput, JSONValue
from ._rpc import Cancelled, GuardRefused, KtestError
from ._scenario import MISSING, Param, Scenario, param, scenario
from .session import KtestClient, KtestConfig
from .toggles import PlayToggle

__all__ = [
    "JSON",
    "JSONError",
    "Json",
    "JSONInput",
    "JSONValue",
    "KtestClient",
    "KtestConfig",
    "MISSING",
    "Action",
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
    "action",
    "param",
    "scenario",
    "seconds",
]
