"""One trial: set up the case's conditions, wait for a settled node, reboot it, watch it recover, check it."""

import threading
import time
from collections.abc import Callable

from ktest import Json, Node, Observation, Test, reboot

from .cases import Case
from .conditions import SETTLE_MAX, SUBNET_ENV, TRIAL_MAX, Lab, apply
from .load import NS

SAMPLERS = ("xtables_lock", "cni_exec", "pressure", "kube_proxy")
STALL_AFTER = 20 * 60  # Flannel still not ready this long into the boot: the trial ends early


def operator_reboot(node: Node) -> int:
    """Reboot mechanism: the lab's platform operator owns the node's power. The script is next to
    the lab's site file. It waits until no other operation claims the node, then asks the operator
    for the reboot."""
    return reboot.command("./reboot-via-operator.sh")(node)


KUBE_PROXY_FROZEN = (
    "cat /sys/fs/cgroup/freezer$(grep freezer /proc/$(pgrep -xo kube-proxy)/cgroup | cut -d: -f3)/freezer.state"
    " 2>/dev/null")


class Trial:

    def __init__(self, t: Test, case: Case, script: str) -> None:
        self.t, self.case, self.script = t, case, script
        self.lab = Lab.from_site(t)
        self.node = self.lab.node

    def run(self) -> None:
        t, node = self.t, self.node
        t.log(self.case.question)
        with t.step("conditions", node=node):
            apply(t, self.lab, self.case.conditions, self.script)
            self._start_background()
        for unit in ("kubelet", "containerd", "flannel-first"):
            node.collect(f"journal-{unit}.log", f"journalctl -b -u {unit} -o short-monotonic --no-pager")
        node.collect("journal-kernel.log", "journalctl -b -k -o short-monotonic --no-pager")
        node.collect("boot-chaos.log",
                     "journalctl -b -t homelab-boot-chaos --no-pager; cat /var/log/homelab-boot-chaos.log 2>/dev/null")

        with t.step("settle", node=node):
            # Not required: the reboot goes ahead anyway.
            t.wait.until(lambda: self.settled() and self.programmed(),
                         timeout=SETTLE_MAX,
                         interval=30,
                         what="settled and programmed",
                         on_timeout="return")
        with t.observe(node, *SAMPLERS) as obs:
            with t.step("reboot", node=node):
                boot = node.reboot(via=operator_reboot, timeout="20m")
                returned = time.monotonic()
                t.wait.until(lambda: t.k8s.boot_id(node) == boot.new_boot_id,
                             timeout="30m",
                             interval=2,
                             what="API reports the new boot")
            with t.step("recovery", node=node):
                recovered, stalled = self._watch(returned)
        self._check(recovered, stalled)
        self._metrics(recovered, obs)

    def settled(self) -> bool:
        """The API reports the node's current boot, it is Ready, Flannel is up, every pod on it is Running and ready."""
        try:
            boot_id = self.node.run("cat /proc/sys/kernel/random/boot_id", timeout=30).stdout.strip()
            if not self.lab.flannel_ready():
                return False
        except Exception:
            return False
        status = (self.t.k8s.get("v1", "Node", self.node.name) or Json()).obj("status")
        ready = [c.str("status", default="") for c in status.objs("conditions") if c.str("type", default="") == "Ready"]
        pods = self.t.k8s.pods(node=self.node)
        return (status.str("nodeInfo", "bootID", default="") == boot_id and ready == ["True"] and bool(pods)
                and all(p.running for p in pods))

    def programmed(self) -> bool:
        """kube-proxy has a KUBE-SVC chain for every Service endpoint (give or take 20, for the churn)."""
        expected = sum(1 for e in self.t.k8s.list("v1", "Endpoints", all_namespaces=True)
                       if e.str("subsets", 0, "addresses", 0, "ip", default=""))
        out = self.node.run("iptables-save -t nat | grep -c '^:KUBE-SVC-'", timeout=120, check=False).stdout.strip()
        return out.isdigit() and abs(int(out) - expected) <= 20

    def stalled(self) -> bool:
        """Flannel is still not ready STALL_AFTER s into the boot (a node that does not answer counts too)."""
        cmd = f'test -s {SUBNET_ENV} || [ "$(cut -d. -f1 /proc/uptime)" -lt {STALL_AFTER} ]'
        try:
            return not self.node.run(cmd, timeout=10, check=False).ok
        except Exception:
            return True

    def _watch(self, returned: float) -> tuple[float | None, bool]:
        """Until settled (returns seconds since the reboot returned), TRIAL_MAX s pass, or Flannel stalls."""
        end = time.monotonic() + TRIAL_MAX
        while time.monotonic() <= end:
            if self.settled():
                return time.monotonic() - returned, False
            if self.stalled():
                self.t.log(f"STALL: Flannel not ready {STALL_AFTER // 60} min after boot; ending the trial early")
                return None, True
            time.sleep(5)
        return None, False

    def _check(self, recovered: float | None, stalled: bool) -> None:
        t, node = self.t, self.node
        if recovered is not None:
            # Ends the node's "disrupted" state, so the run may reboot a node again.
            t.wait.node_ready(node, timeout="2m", on_timeout="return")
        not_running = {p.name: p.state for p in t.k8s.pods(node=node) if not p.running}
        t.check(f"all pods running within {TRIAL_MAX}s of the reboot",
                recovered is not None,
                node=node,
                evidence={
                    "after": recovered,
                    "not running": not_running
                })
        t.check(f"no STALL (Flannel ready within {STALL_AFTER // 60} min of boot)", not stalled, node=node)
        frozen = node.run(KUBE_PROXY_FROZEN, check=False).stdout.strip()
        mounts = node.run("grep -c flannel-startup-hold /proc/self/mountinfo", check=False).stdout.strip()
        t.check("end state: kube-proxy not frozen", frozen in ("THAWED", ""), node=node, evidence=frozen)
        t.check("end state: no hold mounts", mounts == "0", node=node, evidence=mounts)
        t.check("end state: portmap is the real plugin",
                not node.run("mountpoint -q /opt/cni/bin/portmap", check=False).ok,
                node=node)

    def _metrics(self, recovered: float | None, obs: Observation) -> None:
        t, node = self.t, self.node
        if recovered is not None:
            t.metric("all_pods_running_after_reboot", recovered, unit="s", node=node)
        ready = node.run(f"echo $(( $(stat -c %Y {SUBNET_ENV}) - $(awk '/^btime/{{print $2}}' /proc/stat) ))",
                         check=False)
        if ready.ok and ready.stdout.strip().isdigit():
            t.metric("flannel_ready_after_boot", float(ready.stdout), unit="s", node=node)
        lock = obs.summary("xtables_lock", node)
        if lock:
            t.metric("xtables_lock_held_seconds", lock.float("held_seconds", default=0.0), unit="s", node=node)
            t.metric("xtables_lock_max_waiters", lock.float("max_waiters", default=0.0), node=node)

    def _start_background(self) -> None:
        """What runs during the reboot, each in its own thread until the trial ends."""
        t, node, c = self.t, self.node, self.case.conditions
        old_boot = t.k8s.boot_id(node)
        if delay := c.flannel_delay:
            # Flannel's DaemonSet runs only on nodes with the label lab/flannel=yes.
            # The undo puts the label back if the run stops.
            t.k8s.patch("v1",
                        "Node",
                        node.name, {"metadata": {
                            "labels": {
                                "lab/flannel": None
                            }
                        }},
                        undo={"metadata": {
                            "labels": {
                                "lab/flannel": "yes"
                            }
                        }})
            t.background("keep-flannel-off",
                         lambda stop: self._after_new_boot(old_boot, delay, stop, self._allow_flannel))
        else:
            t.k8s.patch("v1", "Node", node.name, {"metadata": {"labels": {"lab/flannel": "yes"}}}, undo=False)
        if c.delete_kube_proxy_while_held:
            t.background("delete-kube-proxy",
                         lambda stop: self._after_new_boot(old_boot, 0, stop, self._delete_kube_proxy))
        if c.delete_pods_before_flannel:
            t.background("delete-pods-before-flannel",
                         lambda stop: self._after_new_boot(old_boot, 45, stop, self._delete_work_pods))
        if every := c.endpoint_churn_every:
            t.background("churn", lambda stop: churn(t, every, stop))

    def _after_new_boot(self, old_boot: str, delay: float, stopping: threading.Event, action: Callable[[],
                                                                                                       None]) -> None:
        if self.t.wait.new_boot(self.node, old_boot, interval=1, stopping=stopping) and not stopping.wait(delay):
            action()

    def _allow_flannel(self) -> None:
        self.t.k8s.patch("v1", "Node", self.node.name, {"metadata": {"labels": {"lab/flannel": "yes"}}}, undo=False)
        self.t.log(f"Flannel allowed on {self.node.name} again")

    def _delete_kube_proxy(self) -> None:
        """3 s after kube-proxy starts in the new boot (while the startup script holds it frozen)."""
        self.t.wait.until(lambda: self.node.run("pgrep -x kube-proxy", check=False).ok,
                          timeout="10m",
                          interval=1,
                          what="kube-proxy started")
        time.sleep(3)
        for p in self.t.k8s.pods("kube-system", selector="k8s-app=kube-proxy", node=self.node):
            self.t.k8s.delete("v1", "Pod", p.name, namespace="kube-system")

    def _delete_work_pods(self) -> None:
        """Four work pods, while pods still wait for Flannel."""
        for p in self.t.k8s.pods(NS, node=self.node, name=r"^work-(10|11|12|13)-"):
            self.t.k8s.delete("v1", "Pod", p.name, namespace=NS)


def churn(t: Test, every: float, stopping: threading.Event) -> None:
    """Restart the next backend Deployment (rolling) every `every` s. Thus the node must program
    Service endpoints again and again."""
    names = [
        d.str("metadata", "name")
        for d in t.k8s.list("apps/v1", "Deployment", namespace=NS, label_selector="role=backend")
    ]
    i = 0
    while names and not stopping.is_set():
        try:
            t.k8s.rollout_restart("Deployment", names[i % len(names)], NS)
        except Exception as e:  # a restart racing the reboot is not the trial's failure
            t.log(f"churn: {e}")
        i += 1
        stopping.wait(every)
