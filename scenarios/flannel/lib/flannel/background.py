"""What runs alongside a trial's reboot, each in its own thread until the trial ends, with the lab's
timings. (lab: trial.sh's lateN, kpdel, earlydel and cN label parts)"""

import threading
import time

from ktest.pods import delete_and_time
from ktest.timing import after_new_boot
from ktest.workloads import churn

from .lab import Lab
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
        lab.t.k8s.patch("v1", "Node", lab.node.name, {"metadata": {"labels": {"lab/flannel": "yes"}}}, undo=False)
        lab.note("late-flannel.log", f"Flannel allowed on {lab.node.name} again ({seconds}s after the new boot was reported)")

    after_new_boot(lab.t, lab.node, old_boot, seconds, allow, stopping, interval=1)


def delete_kube_proxy_while_held(lab: Lab, old_boot: str, stopping: threading.Event) -> None:
    """Delete the node's kube-proxy pod 3 s after kube-proxy starts in the new boot (while the startup
    script holds it frozen), then log that pod's state every 5 s for 10 min."""
    if not lab.t.wait.new_boot(lab.node, old_boot, interval=1, stopping=stopping):
        return
    while not stopping.is_set():
        if lab.node.run("pgrep -x kube-proxy", check=False).ok:
            break
        stopping.wait(1)
    if stopping.wait(3):
        return
    pods = lab.t.k8s.pods("kube-system", selector="k8s-app=kube-proxy", node=lab.node)
    for p in pods:
        lab.t.k8s.delete("v1", "Pod", p.name, namespace="kube-system")
    freezer = lab.node.run(KUBE_PROXY_FREEZER_STATE, timeout=30, check=False).stdout.strip()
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
    if not lab.t.wait.new_boot(lab.node, old_boot, interval=1, stopping=stopping):
        return
    if stopping.wait(45):
        return
    victims = lab.t.k8s.pods(NS, node=lab.node, name=r"^work-(10|11|12|13)-")
    described = [p.name + " " + p.phase for p in victims]
    lab.note("earlydel.log", f"deleting {len(victims)} pods (flannel-ready={_yes_no(lab.flannel_ready())}): {described}")
    delete_and_time(lab.t, victims, note=lambda line: lab.note("earlydel.log", line), interval=2,
                    stopping=stopping, node=lab.node, wait=True)


def churn_endpoints(lab: Lab, every: int, stopping: threading.Event) -> None:
    """Every `every` s, rolling-restart the next backend Deployment (each backs ~312 Services), so the
    node keeps reprogramming Service endpoints. (lab: churn.sh)"""
    churn(lab.t, NS, "role=backend", every, stopping, note=lambda line: lab.note("churn.log", line))
