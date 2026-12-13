"""Does a DaemonSet run exactly one pod on each node that accepts pods?"""

from ktest import Test, scenario

PAUSE = "registry.k8s.io/pause:3.10"
NAMESPACE = "ktest-ds"


@scenario(parallel=True)
def daemonset(t: Test) -> None:
    with t.step("clean up leftovers"):
        t.k8s.delete("v1", "Namespace", NAMESPACE, wait="2m")
    namespace = t.k8s.namespace(NAMESPACE)
    try:
        run(t)
    finally:
        with t.step("cleanup"):
            namespace.undo()


def run(t: Test) -> None:
    with t.step("start a DaemonSet"):
        t.k8s.apply({
            "apiVersion": "apps/v1",
            "kind": "DaemonSet",
            "metadata": {
                "name": "pause",
                "namespace": NAMESPACE
            },
            "spec": {
                "selector": {
                    "matchLabels": {
                        "app": "pause"
                    }
                },
                "template": {
                    "metadata": {
                        "labels": {
                            "app": "pause"
                        }
                    },
                    "spec": {
                        "tolerations": [{
                            "operator": "Exists"
                        }],
                        "containers": [{
                            "name": "pause",
                            "image": PAUSE
                        }]
                    }
                }
            }
        })
    with t.step("one pod runs on each node"):
        names = sorted(
            node.str("metadata", "name") for node in t.k8s.list("v1", "Node")
            if not node.bool("spec", "unschedulable", default=False))
        done = t.wait.until(lambda: sorted(p.node or "" for p in t.k8s.running_pods(NAMESPACE)) == names,
                            timeout="3m",
                            what="one running pod on each node",
                            on_timeout="return")
        t.check(f"one pod runs on each of the {len(names)} nodes",
                done is not None,
                evidence={p.name: f"{p.node} {p.state}"
                          for p in t.k8s.pods(NAMESPACE)})
