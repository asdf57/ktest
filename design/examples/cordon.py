"""SKETCH of the target design (not runnable today). See design/examples/README.md.

Does a cordoned node get no new pods, and get them again when it is uncordoned?

Cordon each node at the same time. For each node, make a pod that can run only on that node, and
check that it stays Pending. Then uncordon the node, and check that the pod runs there.
"""

import time

from ktest_api import Node, NodeGroup, Pod

from ktest import Test, param, scenario

PAUSE = "registry.k8s.io/pause:3.10"
NAMESPACE = "ktest-cordon"  # a fixed name from the test name: the next run finds the leftovers

PARAMS = {"nodes": param(str, "", doc="the nodes to cordon, comma separated. The default is the first worker node")}


def targets(t: Test, nodes: str) -> NodeGroup:
    if nodes:
        return NodeGroup(t.nodes.get(name) for name in nodes.split(","))
    return NodeGroup(t.nodes.group("workers")[:1])


def clean(t: Test, nodes: str) -> None:
    """Idempotent: remove the resources of this test and set the known good state. Correct after any
    earlier run, also one that stopped halfway or was killed."""
    for node in targets(t, nodes):
        node.uncordon()  # sets unschedulable to false, also if it is false
    t.k8s.delete("v1", "Namespace", NAMESPACE, wait="2m")  # no error if it is gone


@scenario(params=PARAMS)
def cordon(t: Test, nodes: str) -> None:
    with t.step("clean up leftovers"):
        clean(t, nodes)

    try:
        t.k8s.namespace(NAMESPACE)  # NEW: returns a Handle. clean() deletes the namespace.

        def one(node: Node) -> None:
            selector = f"app=pinned,node={node.name}"  # the test writes its own labels

            def pod() -> list[Pod]:
                return t.k8s.pods(NAMESPACE, selector=selector)

            with t.step("cordon the node", node=node):
                cordoned = node.cordon()  # NEW: returns a Handle with the old value of spec.unschedulable
                t.k8s.apply({
                    "apiVersion": "v1",
                    "kind": "Pod",
                    "metadata": {
                        "name": "pinned-" + node.name,
                        "namespace": NAMESPACE,
                        "labels": {
                            "app": "pinned",
                            "node": node.name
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
                cordoned.undo()  # NEW: restores the old value now. Nothing calls it later.
                running = t.wait.until(lambda: all(p.running for p in pod()),
                                       timeout="2m",
                                       what=f"the pod runs on {node.name} after uncordon",
                                       on_timeout="return")
                t.check("the pod runs after uncordon", running is not None, node=node)

        targets(t, nodes).run(one)
    finally:
        # The finally is the writer's choice: the cleanup also runs after an exception or the first
        # Ctrl-C. Without it, the next run cleans up at its start.
        with t.step("cleanup"):
            clean(t, nodes)
