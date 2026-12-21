"""Do the pods on the Flannel nodes have the MTU of the Flannel VXLAN network?

VXLAN adds a header of 50 bytes to each packet. On a network with an MTU of 1500, the pod MTU must be
1450. A larger pod MTU breaks large transfers. A smaller one works, but wastes bandwidth. Start one
pause pod on each node that has the Flannel interface flannel.1, and check the MTU of eth0 of each pod.
The test removes its namespace at its start and at its end.
"""

from typing import Any

from ktest_api import NodeGroup

from ktest import Test, scenario

MTU = 1450  # the pod MTU of Flannel VXLAN on a network with an MTU of 1500
PAUSE = "registry.k8s.io/pause:3.10"
NAMESPACE = "ktest-flannel-mtu"


def pause_pod(name: str, node: str) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": NAMESPACE, "labels": {"app": "ktest-flannel-mtu"}},
        "spec": {
            "nodeName": node,  # no scheduler: the pod goes directly to the node
            "containers": [{"name": "pause", "image": PAUSE, "imagePullPolicy": "IfNotPresent"}],
            "terminationGracePeriodSeconds": 0,
        },
    }


@scenario()
def pod_mtu(t: Test) -> None:
    with t.step("clean up leftovers"):
        t.k8s.delete("v1", "Namespace", NAMESPACE, wait="2m", ignore_not_found=True)
    handle = t.k8s.create_namespace(NAMESPACE)
    try:
        check_pods(t)
    finally:
        with t.step("cleanup"):
            handle.undo()


def check_pods(t: Test) -> None:
    with t.step("start one pod on each Flannel node"):
        has_flannel = t.nodes.run(lambda n: n.has_file("/sys/class/net/flannel.1"))  # all nodes at the same time
        nodes = NodeGroup(n for n, found in zip(t.nodes, has_flannel) if found)
        t.check("at least one node runs Flannel (has flannel.1)", bool(nodes), evidence=[n.name for n in t.nodes])
        for node in nodes:
            t.k8s.apply(pause_pod(f"pod-{node.name}", node.name))
        t.wait.until(
            lambda: len([p for p in t.k8s.pods(NAMESPACE) if p.ready]) == len(nodes),
            timeout="3m",
            what="the pods are ready",
        )

    with t.step(f"the MTU of eth0 of each pod is {MTU}"):
        by_node = {pod.node: pod for pod in t.k8s.pods(NAMESPACE)}
        found = nodes.run(lambda node: t.pod_netns(by_node[node.name]).interface("eth0"))  # all pods at the same time
        for pod, eth0 in zip((by_node[node.name] for node in nodes), found):
            mtu = eth0.mtu if eth0 else None
            t.check(f"{pod.label}: the MTU of eth0 is {MTU}", mtu == MTU, node=pod.node, evidence={"mtu": mtu})
