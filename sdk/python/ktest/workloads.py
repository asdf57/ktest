"""Workload churn: what a busy cluster does to the endpoints a node programs."""

import threading
from collections.abc import Callable

from ._api import Test
from ._json import get_str


def churn(t: Test, namespace: str, selector: str, every: float, stopping: threading.Event,
          note: Callable[[str], None] | None = None, kind: str = "Deployment") -> None:
    """Rolling-restart the selected workloads one after the other, one every `every` s, until `stopping`
    is set (run it with t.background). Each restart replaces the workload's pods, so every Service they
    back changes endpoints. Progress goes to `note` (default: the side log churn.log)."""
    if note is None:
        def note(line: str) -> None:
            t.note("churn.log", line)
    names = [d.str("metadata", "name") for d in t.k8s.list("apps/v1", kind, namespace=namespace, label_selector=selector)]
    note(f"== churn every {every:g}s over {len(names)} {kind}s ({selector})")
    i = 0
    while names and not stopping.is_set():
        name = names[i % len(names)]
        i += 1
        try:
            t.k8s.rollout_restart(kind, name, namespace)
        except Exception as e:
            note(f"restart {name} failed: {e}")
        stopping.wait(every)
