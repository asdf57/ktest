"""ktest scenario SDK.

Beyond `t`: ktest.health (recipes), ktest.action (site actions: node.reboot(via="cold_boot"),
node.action(...)). On a node: run, file, has_file, pods, k8s_object, run_script. Command results:
.json(), .lines(). On t: shell, note, settings, background, wait.until / node_ready / new_boot.

A scenario is one decorated function in a Python file:

    from ktest import Test, param, scenario

    @scenario(params={"count": param(int, 3)})
    def my_test(t: Test, count: int) -> None:
        for node in t.nodes:
            res = node.run("uname -r")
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
