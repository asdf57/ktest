"""Do pods start, run, and go away when they are deleted?

Make `count` pause pods in a new namespace, and wait until each pod runs. Then delete the pods, and
wait until they are gone. Record the time of each part.
"""

import time

from ktest import JSON, Test, param, scenario

PAUSE = "registry.k8s.io/pause:3.10"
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


@scenario(params=PARAMS)
def pods(t: Test, count: int) -> None:
    namespace = "ktest-pods-" + t.run_id[-4:]
    t.k8s.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}})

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
