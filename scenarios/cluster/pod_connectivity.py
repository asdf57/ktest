"""Can pods on different nodes reach each other, and their nodes?

Start one pause pod on each node. A pause pod has no shell and no tools, so each command runs in
the network namespace of the pod, with the tools of its node. Then check in both directions:
- eth0 of each pod is up and has an address;
- pings between the pods come back, with low loss and latency;
- the pings go out through eth0 and come in on eth0 of the other pod;
- a packet of the MTU of the source pod crosses to the other pod with Don't Fragment set, and one
  byte more does not (path MTU). A pod MTU that is too large for the path breaks large transfers;
- each node reaches the pod on the other node.
"""

from typing import Any

from ktest_api import Expectation, Node, NodeGroup, Pod, ProbeResult

from ktest import Test, scenario

PAUSE = "registry.k8s.io/pause:3.10"
NAMESPACE = "ktest-net"


def pause_pod(namespace: str, name: str, node: str) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": namespace, "labels": {"app": "ktest-connectivity"}},
        "spec": {
            "nodeName": node,  # no scheduler: the pod goes directly to the node
            "containers": [{"name": "pause", "image": PAUSE, "imagePullPolicy": "IfNotPresent"}],
            "terminationGracePeriodSeconds": 0,
        },
    }


def probe_pods(t: Test, source: Pod, pods: list[Pod], mtu: int) -> list[tuple[ProbeResult, Expectation]]:
    """Probe each other pod from the source pod: 5 pings, then the path MTU. expect_mtu sends packets
    too, so it runs here, in the thread of the node, not in the checks."""
    results = [t.pod_netns(source).probe(t.pod_netns(d)).count(5).run() for d in pods if d is not source]
    return [(r, r.expect_mtu(mtu)) for r in results]


def probe_from_node(t: Test, node: Node, pods: list[Pod]) -> list[tuple[Pod, ProbeResult]]:
    """Probe each pod on the other nodes from the node."""
    return [(pod, node.netns.probe(t.pod_netns(pod)).run()) for pod in pods if pod.node != node.name]


@scenario()
def pod_connectivity(t: Test) -> None:
    with t.step("clean up leftovers"):
        t.k8s.delete("v1", "Namespace", NAMESPACE, wait="2m", ignore_not_found=True)
    handle = t.k8s.create_namespace(NAMESPACE)
    try:
        run(t, NAMESPACE)
    finally:
        with t.step("cleanup"):
            handle.undo()


def run(t: Test, namespace: str) -> None:
    nodes = list(t.nodes)
    with t.step("start one pod on each node"):
        for node in nodes:
            t.k8s.apply(pause_pod(namespace, f"pod-{node.name}", node.name))
        t.wait.until(
            lambda: len([p for p in t.k8s.pods(namespace) if p.ready]) == len(nodes),
            timeout="3m",
            what="the pods are ready",
        )
        pods = t.k8s.pods(namespace)

    by_node = {pod.node: pod for pod in pods}
    mtus: dict[str, int] = {}  # the MTU of eth0 of each pod
    with t.step("each pod has a working eth0"):
        # The nodes read eth0 of their pods at the same time.
        found = NodeGroup(nodes).run(lambda node: t.pod_netns(by_node[node.name]).interface("eth0"))
        for pod, eth0 in zip((by_node[node.name] for node in nodes), found):
            mtus[pod.name] = eth0.mtu if eth0 else 0
            t.check(
                f"{pod.label}: eth0 is up and has an address",
                bool(eth0 and eth0.up and eth0.addresses),
                node=pod.node,
                evidence=eth0,
            )

    with t.step("each pod reaches the other pods"):
        # The nodes probe at the same time. Each source pod probes its destinations one after another.
        found = NodeGroup(nodes).run(lambda n: probe_pods(t, by_node[n.name], pods, mtus[by_node[n.name].name]))
        for results in found:
            for pings, mtu in results:
                t.check(pings.expect_reachable())
                t.check(pings.expect_loss(below=20))
                t.check(pings.expect_latency(max_below_ms=50))
                t.check(pings.expect_path(out="eth0", arrives_on="eth0"))
                t.check(mtu)

    with t.step("each node reaches the pods on the other nodes"):
        for results in NodeGroup(nodes).run(lambda node: probe_from_node(t, node, pods)):
            for _, result in results:
                t.check(result.expect_reachable())
