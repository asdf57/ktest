"""Does a cordoned node get no new pods, and get them again when it is uncordoned?

Cordon each node at the same time. For each node, make a pod that can run only on that node, and
check that it stays Pending. Then uncordon the node, and check that the pod runs there. The test
uncordons the nodes and deletes its namespace at its start and at its end.
"""

import time

import ktest_api
from ktest_api import Node, NodeGroup, Pod

from ktest import Test, param, scenario

PAUSE = "registry.k8s.io/pause:3.10"
NAMESPACE = "ktest-cordon"

PARAMS = {"nodes": param(str, "", doc="the nodes to cordon, comma separated. The default is the first infra node")}


def clean(t: Test, targets: NodeGroup) -> None:
    """Idempotent: uncordon the nodes and delete the namespace of the test."""
    targets.run(lambda node: node.uncordon())
    t.k8s.delete("v1", "Namespace", NAMESPACE, wait="2m")


def pinned_pods(t: Test, node: Node) -> list[Pod]:
    """The pod of the test that can run only on the node."""
    return t.k8s.pods(NAMESPACE, selector=f"ktest/node={node.name}")


def cordon_node(t: Test, node: Node) -> None:
    """Cordon the node, check that its pod stays Pending, uncordon it, and check that the pod runs."""
    with t.step("cordon the node", node=node):
        node.cordon()
        t.k8s.apply(
            {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {
                    "name": "pinned-" + node.name,
                    "namespace": NAMESPACE,
                    "labels": {"ktest/node": node.name},
                },
                "spec": {
                    "nodeSelector": {"kubernetes.io/hostname": node.name},
                    "containers": [{"name": "pause", "image": PAUSE}],
                    "terminationGracePeriodSeconds": 0,
                },
            }
        )
        time.sleep(10)  # the scheduler tries in this time
        pending = pinned_pods(t, node)[0]
        t.check(
            "the pod stays Pending on the cordoned node",
            pending.phase == "Pending" and not pending.node,
            node=node,
            evidence=pending.raw.obj("status"),
        )

    with t.step("uncordon the node", node=node):
        node.uncordon()
        running = t.wait.until(
            lambda: all(p.running for p in pinned_pods(t, node)),
            timeout="2m",
            what=f"the pod runs on {node.name} after uncordon",
            on_timeout="return",
        )
        t.check("the pod runs after uncordon", running is not None, node=node)
        t.check("the pod runs on the uncordoned node", pinned_pods(t, node)[0].node == node.name, node=node)


@scenario(params=PARAMS)
def cordon(t: Test, nodes: str) -> None:
    if nodes:
        targets = NodeGroup(t.nodes.get(name) for name in nodes.split(","))
    else:
        targets = NodeGroup(t.nodes.group("infra")[:1])
    if not targets:
        raise ktest_api.Error('no node to cordon: the inventory group "infra" is empty; use --set nodes=...')

    t.log(f"cordon {len(targets)} nodes: {', '.join(n.name for n in targets)}")
    with t.step("clean up leftovers"):
        clean(t, targets)
    t.k8s.namespace(NAMESPACE)
    try:
        targets.run(lambda node: cordon_node(t, node))
    finally:
        with t.step("cleanup"):
            clean(t, targets)
