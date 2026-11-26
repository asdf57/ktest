"""What runs alongside a trial's reboot, each in its own thread until the trial
ends, with the lab's timings. (lab: trial.sh's lateN, kpdel, earlydel, del and
cN label parts)"""

import threading
import time

from ktest.pods import delete_and_time
from ktest.timing import after_new_boot
from ktest.workloads import churn

from .lab import SUBNET_ENV, Lab
from .load import NS

KUBE_PROXY_FREEZER_STATE = (
    "cat /sys/fs/cgroup/freezer$(grep freezer /proc/$(pgrep -xo kube-proxy)/cgroup | cut -d: -f3)/freezer.state"
)


def _yes_no(value: bool) -> str:
    if value:
        return "yes"
    return "no"


def keep_flannel_off(lab: Lab, seconds: int, old_boot: str, stopping: threading.Event) -> None:
    """Allow Flannel back on the node `seconds` s after the API reports the new boot. The lab's Flannel
    DaemonSet only runs on nodes labelled lab/flannel=yes; the trial removed the label before the reboot."""
    def allow() -> None:
        lab.t.k8s.patch("v1", "Node", lab.node.name, {"metadata": {"labels": {"lab/flannel": "yes"}}})
        lab.note("late-flannel.log", f"Flannel allowed on {lab.node.name} again ({seconds}s after the new boot was reported)")

    after_new_boot(lab.t, lab.node, old_boot, seconds, allow, stopping, interval=1)


def delete_kube_proxy_while_held(lab: Lab, old_boot: str, stopping: threading.Event) -> None:
    """Delete the node's kube-proxy pod 3 s after kube-proxy starts in the new boot (while the startup
    script holds it frozen), then log that pod's state every 5 s for 10 min."""
    if not lab.t.wait.new_boot(lab.node, old_boot, 1, stopping):
        return
    while not stopping.is_set():
        if lab.node.ok("pgrep -x kube-proxy >/dev/null"):
            break
        stopping.wait(1)
    if stopping.wait(3):
        return
    pods = lab.t.k8s.pods("kube-system", selector="k8s-app=kube-proxy", node=lab.node)
    for p in pods:
        lab.t.k8s.delete("v1", "Pod", p.name, namespace="kube-system")
    freezer = lab.node.read(KUBE_PROXY_FREEZER_STATE, timeout=30).stdout.strip()
    lab.note("kpdel.log", f"deleted {[p.name for p in pods]} (kube-proxy freezer: {freezer})")
    started = time.monotonic()
    while time.monotonic() - started < 10 * 60 and not stopping.is_set():
        now = lab.t.k8s.pods("kube-system", selector="k8s-app=kube-proxy", node=lab.node)
        states = "; ".join(f"{p.name} {p.state} restarts={p.restarts}" for p in now)
        lab.note("kpdel.log", f"+{time.monotonic() - started:.0f}s {states} flannel-ready={_yes_no(lab.flannel_ready())}")
        stopping.wait(5)


def delete_pods_before_flannel(lab: Lab, old_boot: str, stopping: threading.Event) -> None:
    """45 s after the API reports the new boot (pods still waiting for Flannel), delete four work pods
    (work-10..13) and log how long each takes to go."""
    if not lab.t.wait.new_boot(lab.node, old_boot, 1, stopping):
        return
    if stopping.wait(45):
        return
    victims = lab.t.k8s.pods(NS, node=lab.node, name=r"^work-(10|11|12|13)-")
    described = [p.name + " " + p.phase for p in victims]
    lab.note("earlydel.log", f"deleting {len(victims)} pods (flannel-ready={_yes_no(lab.flannel_ready())}): {described}")
    delete_and_time(lab.t, victims, note=lambda line: lab.note("earlydel.log", line), interval=2,
                    stopping=stopping, node=lab.node, wait=True)


def delete_pods_after_flannel(lab: Lab, old_boot: str, stopping: threading.Event) -> None:
    """20 s after Flannel is ready, once at least 3 of the targets are Running (waiting at most 5 min),
    delete the Running ones of pod-0, the hostPort pod work-01 and work-03..05. Log how long each takes
    to go, and every 30 s for up to an hour the node's CNI-DN chains and Terminating pods.
    (lab: delete-during-boot.sh)"""
    log = f"del-{lab.label}.log"
    if not lab.t.wait.new_boot(lab.node, old_boot, 2, stopping):
        return
    if not lab.t.wait.file(lab.node, SUBNET_ENV, 3, stopping):
        return
    if stopping.wait(20):
        return
    targets = r"^(pod-0|work-(01|03|04|05)-)"
    for _ in range(60):  # 60 x 5 s: at most 5 min
        running = [p for p in lab.t.k8s.pods(NS, node=lab.node, name=targets) if p.phase == "Running"]
        if len(running) >= 3:
            break
        if stopping.wait(5):
            break
    victims = [p for p in lab.t.k8s.pods(NS, node=lab.node, name=targets) if p.phase == "Running"]
    started = time.monotonic()
    lab.note(log, f"deleting {len(victims)} Running pods: {' '.join(p.name for p in victims)}")
    delete_and_time(lab.t, victims, note=lambda line: lab.note(log, line), interval=5, stopping=stopping, node=lab.node)
    while time.monotonic() - started < 60 * 60 and not stopping.is_set():
        # The lab node uses iptables-legacy; CNI-DN chains are portmap's per-pod hostPort DNAT chains.
        chains = lab.node.read("iptables-legacy-save -t nat | awk '/^:CNI-DN-/{n++} END{print n+0}'", timeout=120).stdout.strip()
        terminating = sum(p.deleting for p in lab.t.k8s.pods(NS, node=lab.node))
        lab.note(log, f"+{time.monotonic() - started:.0f}s CNI-DN chains: {chains} terminating={terminating}")
        stopping.wait(30)


def churn_endpoints(lab: Lab, every: int, stopping: threading.Event) -> None:
    """Every `every` s, rolling-restart the next backend Deployment (each backs ~312 Services), so the
    node keeps reprogramming Service endpoints. (lab: churn.sh)"""
    churn(lab.t, NS, "role=backend", every, stopping, note=lambda line: lab.note("churn.log", line))
