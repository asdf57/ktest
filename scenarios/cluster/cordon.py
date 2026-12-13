"""Does a cordoned node get no new pods, and get them again when it is uncordoned?

Cordon each node at the same time. For each node, make a pod that can run only on that node, and
check that it stays Pending. Then uncordon the node, and check that the pod runs there. The test
uncordons the nodes and deletes its namespace at its start and at its end.
"""

import time

from ktest_api import Node, NodeGroup, Pod

from ktest import Test, param, scenario

PAUSE = "registry.k8s.io/pause:3.10"
NAMESPACE = "ktest-cordon"

PARAMS = {"nodes": param(str, "", doc="the nodes to cordon, comma separated. The default is the first infra node")}


def clean(t: Test, targets: NodeGroup) -> None:
    """Idempotent: uncordon the nodes and delete the namespace of the test."""
    for node in targets:
        node.uncordon()
    t.k8s.delete("v1", "Namespace", NAMESPACE, wait="2m")


@scenario(params=PARAMS)
def cordon(t: Test, nodes: str) -> None:
    if nodes:
        targets = NodeGroup(t.nodes.get(name) for name in nodes.split(","))
    else:
        targets = NodeGroup(t.nodes.group("infra")[:1])

    t.log(f"cordon {len(targets)} nodes: {', '.join(n.name for n in targets)}")
    namespace = NAMESPACE

    with t.step("clean up leftovers"):
        clean(t, targets)
    t.k8s.namespace(NAMESPACE)

    def one(node: Node) -> None:
        selector = f"ktest/node={node.name}"

        def pod() -> list[Pod]:
            return t.k8s.pods(namespace, selector=selector)

        with t.step("cordon the node", node=node):
            node.cordon()
            t.k8s.apply({
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {
                    "name": "pinned-" + node.name,
                    "namespace": namespace,
                    "labels": {
                        "ktest/node": node.name
                    }
                },
                "spec": {
                    "nodeSelector": {
                        "kubernetes.io/hostname": node.name
                    },
                    "containers": [{
                        "name": "pause",
                        "image": PAUSE
                    }],
                    "terminationGracePeriodSeconds": 0
                }
            })
            time.sleep(10)  # the scheduler tries in this time
            pending = pod()[0]
            t.check("the pod stays Pending on the cordoned node",
                    pending.phase == "Pending" and not pending.node,
                    node=node,
                    evidence=pending.raw.obj("status"))

        with t.step("uncordon the node", node=node):
            node.uncordon()
            running = t.wait.until(lambda: all(p.running for p in pod()),
                                   timeout="2m",
                                   what=f"the pod runs on {node.name} after uncordon",
                                   on_timeout="return")
            t.check("the pod runs after uncordon", running is not None, node=node)
            t.check("the pod runs on the uncordoned node", pod()[0].node == node.name, node=node)

    try:
        targets.run(one)
    finally:
        with t.step("cleanup"):
            clean(t, targets)
