"""Is the pod network healthy on the node? A throwaway pod there must reach every node and the API
server through eth0, carry full-size packets at its interface's MTU without fragmenting, and keep
ping loss and latency low. Each finding is a check with its evidence in the run dir; the pod is
removed at the end. The other nodes are only pinged (and watched with tcpdump), never changed.

    python3 demos/network_check.py
"""

from lab import NODE, config

from ktest import Json, KtestClient

with KtestClient(config()) as api:
    namespace = "ktest-demo-" + api.run_id[-4:]
    api.k8s.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}})
    api.k8s.apply({
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": "probe",
            "namespace": namespace
        },
        "spec": {
            "nodeName": NODE,
            "terminationGracePeriodSeconds": 0,
            "containers": [{
                "name": "pause",
                "image": "registry.k8s.io/pause:3.10"
            }]
        },
    })
    pod = api.wait.until(lambda: next((p for p in api.k8s.pods(namespace) if p.running), None),
                         timeout="3m",
                         what="pod running")
    assert pod is not None  # until() returns the first truthy value

    eth0 = next(i for i in pod.interfaces() if i.name == "eth0")
    print(f"{pod.label} on {NODE}: eth0 {', '.join(eth0.addresses)}, MTU {eth0.mtu}")

    api_server = api.k8s.get("v1", "Endpoints", "kubernetes", namespace="default") or Json()
    api_ip = api_server.str("subsets", 0, "addresses", 0, "ip", default="")

    for other in api.nodes:
        result = pod.probe(other).count(5).run()
        ok = all([
            result.expect_reachable(),
            result.expect_loss(below=20),
            result.expect_path(out="eth0"),
            result.expect_latency(max_below_ms=20)
        ])
        print(f"  -> node {other.name:<10} {result.received}/{result.sent} back,"
              f" avg {result.rtt_avg} ms {'ok' if ok else 'FAILED'}")
    if api_ip:
        result = pod.probe(api_ip).count(5).run()
        print(f"  -> API server {api_ip}: {result.received}/{result.sent} back"
              f" {'ok' if result.expect_reachable() else 'FAILED'}")

    # Full-size packets across the overlay (to another node's flannel.1), don't-fragment set: the
    # pod's MTU must fit and one byte more must not - else the overlay fragments or drops.
    for remote in api.nodes.others(NODE):
        if remote.has_file("/sys/class/net/flannel.1"):
            fits = pod.probe(remote.at("flannel.1")).run().expect_mtu(eth0.mtu)
            print(f"  path MTU {eth0.mtu} over VXLAN to {remote.name}: {'ok' if fits else 'FAILED'}")
    print(f"  details: {api.run_dir}")
