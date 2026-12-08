"""Do pods schedule, run, and go away again when deleted?

Creates `count` pause pods in a fresh namespace, waits until every one is Running on some node,
deletes them and waits until they are gone. Records how long each half took.
"""

import time

from ktest import JSON, Test, param, scenario

PAUSE = "registry.k8s.io/pause:3.10"


def pause_pod(namespace: str, name: str) -> JSON:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "namespace": namespace
        },
        "spec": {
            "containers": [{
                "name": "pause",
                "image": PAUSE
            }],
            "terminationGracePeriodSeconds": 0
        }
    }


@scenario(params={"count": param(int, 10, doc="how many pods")})
def pods(t: Test, count: int) -> None:
    namespace = "ktest-pods-" + t.run_id[-4:]
    t.k8s.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}})

    started = time.monotonic()
    for i in range(count):
        t.k8s.apply(pause_pod(namespace, f"pause-{i}"))
    running = t.wait.until(lambda: len([p for p in t.k8s.pods(namespace) if p.running]) == count,
                           timeout="3m",
                           what=f"{count} pods running",
                           on_timeout="return")
    t.check(f"all {count} pods running", running is not None, evidence={p.name: p.state for p in t.k8s.pods(namespace)})
    t.check("every pod was given a node", all(p.node for p in t.k8s.pods(namespace)))
    t.metric("pods_running_after", time.monotonic() - started, unit="s")

    started = time.monotonic()
    for p in t.k8s.pods(namespace):
        t.k8s.delete("v1", "Pod", p.name, namespace=namespace)
    gone = t.wait.until(lambda: not t.k8s.pods(namespace), timeout="2m", what="pods gone", on_timeout="return")
    t.check("all pods gone after delete", gone is not None, evidence=[p.name for p in t.k8s.pods(namespace)])
    t.metric("pods_gone_after", time.monotonic() - started, unit="s")
