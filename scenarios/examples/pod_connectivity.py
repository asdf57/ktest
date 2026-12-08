"""Can pods on different nodes reach each other, and their nodes?

Starts one bare `pause` pod per node (no shell, no tools: everything runs in the
pod's network namespace with the node's own tools), then checks, in both
directions:
- the pod's eth0 is up with an address;
- pod-to-pod pings come back, with low loss and latency;
- the requests leave through eth0 and arrive on the other pod's eth0;
- the path carries full-size packets without fragmenting (path MTU);
- each node reaches the pod on the other node.
"""

from ktest import JSON, Test, param, scenario

PAUSE = "registry.k8s.io/pause:3.10"


def pause_pod(namespace: str, name: str, node: str) -> JSON:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": {
                "app": "ktest-connectivity"
            }
        },
        "spec": {
            "nodeName": node,  # one pod per node, placed directly
            "containers": [{
                "name": "pause",
                "image": PAUSE,
                "imagePullPolicy": "IfNotPresent"
            }],
            "terminationGracePeriodSeconds": 0,
        },
    }


@scenario(params={"mtu": param(int, 1500, doc="the pod network's expected MTU")})
def pod_connectivity(t: Test, mtu: int) -> None:
    nodes = list(t.nodes)
    namespace = "ktest-net-" + t.run_id[-4:]

    with t.step("one pod per node"):
        t.k8s.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}})
        for node in nodes:
            t.k8s.apply(pause_pod(namespace, f"pod-{node.name}", node.name))
        t.wait.until(lambda: len([p for p in t.k8s.pods(namespace) if p.ready]) == len(nodes),
                     timeout="3m",
                     what="the pods are ready")
        pods = t.k8s.pods(namespace)

    with t.step("each pod has a working eth0"):
        for pod in pods:
            eth0 = [i for i in pod.interfaces() if i.name == "eth0"]
            t.check(f"{pod.label}: eth0 up with an address",
                    bool(eth0 and eth0[0].up and eth0[0].addresses),
                    node=pod.node,
                    evidence=eth0)

    with t.step("pod to pod, both ways"):
        for source in pods:
            for destination in pods:
                if source is destination:
                    continue
                result = source.probe(destination).count(5).run()
                result.expect_reachable()
                result.expect_loss(below=20)
                result.expect_latency(max_below_ms=50)
                result.expect_path(out="eth0", arrives_on="eth0")
                source.probe(destination).run().expect_mtu(mtu)

    with t.step("node to the pod on the other node"):
        for node in nodes:
            for pod in pods:
                if pod.node != node.name:
                    node.probe(pod).run().expect_reachable()
