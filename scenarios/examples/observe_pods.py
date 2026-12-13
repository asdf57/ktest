"""Do the node samplers, the journal and the boot timeline work on a node?

Start and stop pods on the first node of the workers group while the agent samplers run (xtables
lock, CNI and iptables processes, pressure, kube-proxy). Then read the boot timeline and the
containerd journal. The test does not disrupt the node. Thus it is a good first test for a new site.
The test deletes its Deployments at its start and at its end.
"""

import dataclasses

from ktest_api import JSON, Node
from ktest import Test, param, scenario

PAUSE = "registry.k8s.io/pause:3.10"
DEPLOYMENTS = ("ktest-hostport", "ktest-plain")
PARAMS = {
    "pods": param(int, 20, doc="the number of pods to start"),
}


def deployment(name: str, node: str, replicas: int, host_port: bool = False) -> JSON:
    container: JSON = {"name": "pause", "image": PAUSE}
    if host_port:
        container["ports"] = [{"containerPort": 8080, "hostPort": 28080}]
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": name,
            "namespace": "default"
        },
        "spec": {
            "replicas": replicas,
            "selector": {
                "matchLabels": {
                    "app": name
                }
            },
            "template": {
                "metadata": {
                    "labels": {
                        "app": name
                    }
                },
                "spec": {
                    "nodeSelector": {
                        "kubernetes.io/hostname": node
                    },
                    "terminationGracePeriodSeconds": 1,
                    "containers": [container],
                },
            },
        },
    }


def clean(t: Test) -> None:
    """Idempotent: delete the Deployments of the test, and wait until they are gone."""
    for name in DEPLOYMENTS:
        t.k8s.delete("apps/v1", "Deployment", name, namespace="default", wait="2m")


@scenario(params=PARAMS)
def observe_pods(t: Test, pods: int) -> None:
    target = t.nodes.group("workers")[0]
    with t.step("clean up leftovers"):
        clean(t)
    try:
        run(t, pods, target)
    finally:
        with t.step("cleanup"):
            clean(t)


def run(t: Test, pods: int, target: Node) -> None:
    with t.observe(target, "xtables_lock", "cni_exec", "pressure", "kube_proxy") as obs:
        with t.step("start the pods", node=target):
            # Only one pod on a node can use a hostPort. This pod makes the portmap plugin run.
            t.k8s.apply(deployment("ktest-hostport", target.name, 1, host_port=True))
            t.k8s.apply(deployment("ktest-plain", target.name, pods))
            t.wait.until(lambda: len(t.k8s.running_pods("default", node=target, name="^ktest-")) == pods + 1,
                         timeout=300,
                         interval=2,
                         what="the pods run")
        with t.step("stop the pods", node=target):
            t.k8s.delete("apps/v1", "Deployment", "ktest-plain", namespace="default")
            t.k8s.delete("apps/v1", "Deployment", "ktest-hostport", namespace="default")
            t.wait.until(lambda: not t.k8s.pods("default", node=target, name="^ktest-"),
                         timeout=300,
                         interval=2,
                         what="the pods are gone")

    execs = obs.summary("cni_exec", target)
    lock = obs.summary("xtables_lock", target)
    proxy = obs.summary("kube_proxy", target)
    t.artifact("summaries.json", {
        "cni_exec": execs,
        "xtables_lock": lock,
        "kube_proxy": proxy,
        "pressure": obs.summary("pressure", target)
    })
    t.check("the agent traced the CNI plugin runs",
            execs.int("processes", default=0) > 0,
            node=target,
            evidence=execs.get("by_program"))
    t.check("the agent sampled the xtables lock", lock.int("records", default=0) > 0, node=target, evidence=lock)
    t.check("the agent read the kube-proxy metrics",
            proxy.get("syncs") is not None,
            severity="warn",
            node=target,
            evidence=proxy)
    t.metric("max_concurrent_cni_processes", execs.int("max_concurrent", default=0), node=target)
    t.metric("xtables_lock_held_seconds", lock.float("held_seconds", default=0), unit="s", node=target)

    timeline = target.boot_timeline(units=["containerd.service", "kubelet.service"],
                                    files=["/etc/cni/net.d"],
                                    processes=["kubelet"])
    t.artifact("boot-timeline.json", dataclasses.asdict(timeline))
    kubelet = timeline.units.get("kubelet.service")
    t.check("kubelet is active and started after containerd",
            kubelet is not None and kubelet.active_state == "active"
            and timeline.since(timeline.units["containerd.service"].active, kubelet.main_started) is not None,
            node=target,
            evidence={"units": {
                name: vars(unit)
                for name, unit in timeline.units.items()
            }})
    t.check("no systemd unit failed", not timeline.failed, severity="warn", node=target, evidence=timeline.failed)
    sandboxes = target.journal(units=["containerd.service"],
                               grep=r"RunPodSandbox",
                               group=r"RunPodSandbox for &PodSandboxMetadata\{Name:([a-z-]+)")
    t.check("the containerd journal shows the sandboxes",
            sandboxes.matched > 0,
            node=target,
            evidence={
                "matched": sandboxes.matched,
                "groups": dict(list(sandboxes.groups.items())[:5])
            })
