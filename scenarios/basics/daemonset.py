"""Does a DaemonSet get exactly one running pod on every node that takes pods?"""

from ktest import Test, scenario

PAUSE = "registry.k8s.io/pause:3.10"


@scenario
def daemonset(t: Test) -> None:
    namespace = "ktest-ds-" + t.run_id[-4:]
    t.k8s.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}})
    t.k8s.apply({
        "apiVersion": "apps/v1",
        "kind": "DaemonSet",
        "metadata": {
            "name": "pause",
            "namespace": namespace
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
    nodes = sorted(
        n.str("metadata", "name") for n in t.k8s.list("v1", "Node")
        if not n.bool("spec", "unschedulable", default=False))

    def one_per_node() -> bool:
        pods = [p for p in t.k8s.pods(namespace) if p.running]
        return sorted(p.node or "" for p in pods) == nodes

    ok = t.wait.until(one_per_node, timeout="3m", what="one running pod per node", on_timeout="return")
    t.check(f"one running pod on each of {len(nodes)} nodes",
            ok is not None,
            evidence={p.name: f"{p.node} {p.state}"
                      for p in t.k8s.pods(namespace)})
