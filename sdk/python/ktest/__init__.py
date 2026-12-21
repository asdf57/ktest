"""ktest tests a running Kubernetes cluster.

A test is a Python file with one @scenario function. The function gets `t`, a Test.
Test holds the platform objects: t.nodes, t.node(), t.k8s, t.wait, t.ansible and t.pod_netns.
Test also has the functions of a test: checks, metrics, artifacts, steps, background tasks and
observations.
Import the platform types (Node, Pod, NodeGroup...) from ktest_api.
"""

from ._scenario import MISSING, Param, Scenario, param, scenario
from ._test import Background, Test
from .observe import Observation, Segment
from .observe.summary import (
    CniExecSummary,
    KubeProxySummary,
    LockHold,
    LockSummary,
    Peak,
    PressureSummary,
    Process,
    ProcsSummary,
    ProgramStats,
    Summaries,
    Window,
)

__all__ = [
    "MISSING",
    "Background",
    "CniExecSummary",
    "KubeProxySummary",
    "LockHold",
    "LockSummary",
    "Observation",
    "Param",
    "Peak",
    "PressureSummary",
    "Process",
    "ProcsSummary",
    "ProgramStats",
    "Scenario",
    "Segment",
    "Summaries",
    "Test",
    "Window",
    "param",
    "scenario",
]
