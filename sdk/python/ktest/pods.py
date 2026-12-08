"""Pod actions that tests time."""

import threading
import time
from collections.abc import Callable

from ._api import Node, Pod, Test
from ._json import get_str


def delete_and_time(t: Test, pods: list[Pod], note: Callable[[str], None] | None = None, interval: float = 5,
                    stopping: threading.Event | None = None, node: Node | None = None, wait: bool = False) -> None:
    """Delete the pods (without waiting), then time how long each takes to be gone: deleted, or replaced by
    a pod with the same name and a new UID. Each one's time goes to `note` (default: the side log
    pod-deletions.log) and to the metric pod_gone_after_delete. With wait=True, return only when every pod
    is gone (or `stopping` is set); otherwise the timing goes on in the background."""
    stop = stopping or threading.Event()
    if note is None:
        def note(line: str) -> None:
            t.note("pod-deletions.log", line)
    started = time.monotonic()
    for p in pods:
        t.k8s.delete("v1", "Pod", p.name, namespace=p.namespace)

    def watch(p: Pod) -> None:
        while not stop.is_set():
            current = t.k8s.get("v1", "Pod", p.name, namespace=p.namespace)
            if current is None or current.str("metadata", "uid", default="") != p.uid:
                seconds = time.monotonic() - started
                note(f"{p.name} (uid {p.uid[:8]}) gone after {seconds:.0f}s")
                t.metric("pod_gone_after_delete", seconds, unit="s", node=node)
                return
            stop.wait(interval)

    watchers = [threading.Thread(target=watch, args=(p,), daemon=True) for p in pods]
    for w in watchers:
        w.start()
    if wait:
        for w in watchers:
            w.join()
