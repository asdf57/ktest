"""ktest scenario SDK.

Beyond `t`: ktest.health (recipes). On a node: run, file, has_file, pods, k8s_object, reboot.
Command results: .json(), .lines(). On t: shell, settings, background, wait.until / node_ready /
new_boot.

A scenario is one decorated function in a Python file:

    from ktest import Test, param, scenario

    @scenario(params={"count": param(int, 3)})
    def my_test(t: Test, count: int) -> None:
        for node in t.nodes:
            res = node.run("uname -r")
            t.check(f"{node.name} answers", res.ok)

Run it with `uv run ktest run my_test.py --set count=5`.

Everything is typed, with no Any. What ktest hands back as JSON (Kubernetes objects, command
output via .json(), inventory vars, sampler summaries) is a Json: a dict with typed reads along a
path that chain - pod.raw.str("spec", "nodeName", default=None), res.json().objs("items"). A
missing key or another type raises JSONError naming the path, unless a default is given.
"""

from ._api import (
    Boot,
    BootTimeline,
    CommandFailed,
    Duration,
    Handle,
    Hooks,
    Journal,
    JournalEntry,
    Node,
    NodeGroup,
    Pod,
    RebootMethod,
    Result,
    Unit,
    WaitResult,
    WaitTimeout,
    Process,
    seconds,
    shell,
)
from ._test import Background, Test
from .observe import Observation, Segment
from ._json import JSON, Json, JSONError, JSONInput, JSONValue
from ._engine import Cancelled, GuardRefused, KtestError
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
    "Background",
    "Boot",
    "BootTimeline",
    "Cancelled",
    "CommandFailed",
    "Duration",
    "GuardRefused",
    "Handle",
    "Hooks",
    "Journal",
    "JournalEntry",
    "KtestError",
    "Node",
    "NodeGroup",
    "Observation",
    "Param",
    "Pod",
    "RebootMethod",
    "Result",
    "Scenario",
    "Segment",
    "Test",
    "Unit",
    "WaitResult",
    "WaitTimeout",
    "Process",
    "param",
    "scenario",
    "seconds",
    "shell",
]
