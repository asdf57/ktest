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

from ktest_api import JSON
from ktest import Test, scenario

PAUSE = "registry.k8s.io/pause:3.10"
NAMESPACE = "ktest-net"


def pause_pod(namespace: str, name: str, node: str) -> JSON:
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


@scenario()
def pod_connectivity(t: Test) -> None:
    with t.step("clean up leftovers"):
        t.k8s.delete("v1", "Namespace", NAMESPACE, wait="2m")
    handle = t.k8s.namespace(NAMESPACE)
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

    mtus: dict[str, int] = {}  # the MTU of eth0 of each pod
    with t.step("each pod has a working eth0"):
        for pod in pods:
            eth0 = [i for i in pod.interfaces() if i.name == "eth0"]
            mtus[pod.name] = eth0[0].mtu if eth0 else 0
            t.check(
                f"{pod.label}: eth0 is up and has an address",
                bool(eth0 and eth0[0].up and eth0[0].addresses),
                node=pod.node,
                evidence=eth0,
            )

    with t.step("each pod reaches the other pods"):
        for source in pods:
            for destination in pods:
                if source is destination:
                    continue
                result = source.probe(destination).count(5).run()
                t.check(result.expect_reachable())
                t.check(result.expect_loss(below=20))
                t.check(result.expect_latency(max_below_ms=50))
                t.check(result.expect_path(out="eth0", arrives_on="eth0"))
                t.check(source.probe(destination).run().expect_mtu(mtus[source.name]))

    with t.step("each node reaches the pods on the other nodes"):
        for node in nodes:
            for pod in pods:
                if pod.node != node.name:
                    t.check(node.probe(pod).run().expect_reachable())
