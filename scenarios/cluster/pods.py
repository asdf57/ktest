"""Do pods start, run, and go away when they are deleted?

Make `count` pause pods in the namespace ktest-pods, and wait until each pod runs. Then delete the
pods, and wait until they are gone. Record the time of each part. The test removes its namespace at
its start and at its end.
"""

import time

from ktest_api import JSON
from ktest import Test, param, scenario

PAUSE = "registry.k8s.io/pause:3.10"
NAMESPACE = "ktest-pods"
PARAMS = {"count": param(int, 10, doc="the number of pods")}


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


@scenario(params=PARAMS, parallel=True)
def pods(t: Test, count: int) -> None:
    with t.step("clean up leftovers"):
        t.k8s.delete("v1", "Namespace", NAMESPACE, wait="2m")
    handle = t.k8s.namespace(NAMESPACE)
    try:
        run(t, count, NAMESPACE)
    finally:
        with t.step("cleanup"):
            handle.undo()


def run(t: Test, count: int, namespace: str) -> None:
    with t.step("start the pods"):
        started = time.monotonic()
        for i in range(count):
            t.k8s.apply(pause_pod(namespace, f"pause-{i}"))

        running = t.wait.until(lambda: len(t.k8s.running_pods(namespace)) == count,
                               timeout="3m",
                               what=f"{count} pods run",
                               on_timeout="return")

        t.check(f"all {count} pods run", running is not None, evidence={p.name: p.state for p in t.k8s.pods(namespace)})
        t.check("each pod has a node", all(p.node for p in t.k8s.pods(namespace)))
        t.metric("pods_running_after", time.monotonic() - started, unit="s")

    with t.step("delete the pods"):
        started = time.monotonic()
        for pod in t.k8s.pods(namespace):
            t.k8s.delete("v1", "Pod", pod.name, namespace=namespace)

        gone = t.wait.until(lambda: not t.k8s.pods(namespace),
                            timeout="2m",
                            what="the pods are gone",
                            on_timeout="return")

        t.check("all pods are gone after the delete",
                gone is not None,
                evidence=[p.name for p in t.k8s.pods(namespace)])

        t.metric("pods_gone_after", time.monotonic() - started, unit="s")
