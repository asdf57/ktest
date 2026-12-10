"""Inject 100 ms of latency into one pod's network and watch it come and go: two throwaway pods on
the node, ping between them, add a netem delay inside one pod's namespace (with its undo journalled
before it runs), ping again, undo, ping again. The pods, the namespace and the qdisc are gone at
the end however the script ends - Ctrl-C included.

    python3 demos/pod_latency.py
"""

import secrets

from lab import NODE, config, report

from ktest_api import JSON, Pod, connect

DELAY_MS = 100


def pause_pod(ns: str, pod: str, node: str) -> JSON:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": pod,
            "namespace": ns
        },
        "spec": {
            "nodeName": node,
            "containers": [{
                "name": "pause",
                "image": "registry.k8s.io/pause:3.10"
            }],
            "terminationGracePeriodSeconds": 0,
        },
    }


def ping(source: Pod, destination: Pod) -> float:
    result = source.probe(destination).count(10).run()
    result.expect_reachable()
    return result.rtt_avg or 0.0


with connect(config()) as api:
    namespace = "ktest-demo-" + secrets.token_hex(2)
    api.k8s.namespace(namespace)
    for name in ("a", "b"):
        api.k8s.apply(pause_pod(namespace, name, NODE))
    api.wait.until(lambda: len(api.k8s.running_pods(namespace)) == 2, timeout="3m", what="both pods running")
    a, b = sorted(api.k8s.pods(namespace), key=lambda p: p.name)

    before = ping(a, b)
    delay = a.run(f"tc qdisc add dev eth0 root netem delay {DELAY_MS}ms", undo="tc qdisc del dev eth0 root")
    during = ping(a, b)
    delay.handle.undo()  # or leave it: close() would remove it anyway
    after = ping(a, b)

    print(f"{a.label} -> {b.label} on {NODE}, average RTT over 10 pings:")
    print(f"  before        {before:8.3f} ms")
    print(f"  netem {DELAY_MS} ms  {during:8.3f} ms")
    print(f"  undone        {after:8.3f} ms")

    report(f"netem adds about {DELAY_MS} ms",
           during - before >= DELAY_MS * 0.9,
           evidence={
               "before": before,
               "during": during
           })
    report("undo brings it back", after < before + 5, evidence={"before": before, "after": after})
