"""ktest: tests for Kubernetes nodes. A scenario is a Python function with @scenario; it gets
`t`, a Test. Test is a ktest_api.Platform (t.node, t.k8s, t.wait, t.ansible) with the functions of
a test: checks, metrics, artifacts, steps, background tasks and observations. Import the platform
types (Node, Pod, Json...) from ktest_api.
"""

from ._scenario import MISSING, Param, Scenario, param, scenario
from ._test import Background, Test
from .observe import Observation, Segment

__all__ = [
    "MISSING",
    "Background",
    "Observation",
    "Param",
    "Scenario",
    "Segment",
    "Test",
    "param",
    "scenario",
]
