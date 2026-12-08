"""Observe one node while pods come and go on it: the agent's samplers
(xtables lock, CNI/iptables processes, pressure, kube-proxy), the journal
helper and the boot timeline. Non-disruptive; good for checking a new site."""

import dataclasses

from ktest import JSON, Test, param, scenario


def deployment(name: str, node: str, replicas: int, host_port: bool = False) -> JSON:
    container: JSON = {"name": "pause", "image": "registry.k8s.io/pause:3.10"}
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


@scenario(params={"pods": param(int, 20), "node": param(str, doc="the node to observe")})
def observe_pods(t: Test, pods: int, node: str) -> None:
    target = t.node(node)
    with t.observe(target, "xtables_lock", "cni_exec", "pressure", "kube_proxy") as obs:
        with t.step("pods up", node=target):
            # Only one pod per node can bind a hostPort; the rest stay Pending, the first one exercises portmap.
            t.k8s.apply(deployment("ktest-hostport", target.name, 1, host_port=True))
            t.k8s.apply(deployment("ktest-plain", target.name, pods))
            t.wait.until(lambda: sum(p.running for p in t.k8s.pods("default", node=target, name="^ktest-")) == pods + 1,
                         timeout=300,
                         interval=2,
                         what="pods running")
        with t.step("pods down", node=target):
            t.k8s.delete("apps/v1", "Deployment", "ktest-plain", namespace="default")
            t.k8s.delete("apps/v1", "Deployment", "ktest-hostport", namespace="default")
            t.wait.until(lambda: not t.k8s.pods("default", node=target, name="^ktest-"),
                         timeout=300,
                         interval=2,
                         what="pods gone")

    execs = obs.summary("cni_exec", target)
    lock = obs.summary("xtables_lock", target)
    proxy = obs.summary("kube_proxy", target)
    t.artifact("summaries.json", {
        "cni_exec": execs,
        "xtables_lock": lock,
        "kube_proxy": proxy,
        "pressure": obs.summary("pressure", target)
    })
    t.check("CNI plugin runs were traced",
            execs.int("processes", default=0) > 0,
            node=target,
            evidence=execs.get("by_program"))
    t.check("xtables lock was sampled", lock.int("records", default=0) > 0, node=target, evidence=lock)
    t.check("kube-proxy metrics were read",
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
    t.check("kubelet active and started after containerd",
            kubelet is not None and kubelet.active_state == "active"
            and timeline.since(timeline.units["containerd.service"].active, kubelet.main_started) is not None,
            node=target,
            evidence={"units": {
                k: vars(v)
                for k, v in timeline.units.items()
            }})
    t.check("no failed systemd units", not timeline.failed, severity="warn", node=target, evidence=timeline.failed)
    sandboxes = target.journal(units=["containerd.service"],
                               grep=r"RunPodSandbox",
                               group=r"RunPodSandbox for &PodSandboxMetadata\{Name:([a-z-]+)")
    t.check("containerd journal shows the sandboxes",
            sandboxes.matched > 0,
            node=target,
            evidence={
                "matched": sandboxes.matched,
                "groups": dict(list(sandboxes.groups.items())[:5])
            })
