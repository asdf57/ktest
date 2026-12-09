"""One trial: set the conditions of the case, wait until the node settles, reboot the node, watch
the recovery, and check the result."""

import threading
import time
from collections.abc import Callable

from ktest import JSON, Json, Observation, Test, reboot

from .cases import Case
from .conditions import SETTLE_MAX, SUBNET_ENV, TRIAL_MAX, Lab, apply
from .load import NS

SAMPLERS = ("xtables_lock", "cni_exec", "pressure", "kube_proxy")
STALL_AFTER = 20 * 60  # if Flannel is not ready this long after the boot starts, the trial ends early

# The platform operator of the lab controls the power of the node. The script is in the directory of
# the site file of the lab. It waits until no other operation uses the node. Then the operator
# reboots the node.
OPERATOR_SCRIPT = "./reboot-via-operator.sh"

KUBE_PROXY_FROZEN = (
    "cat /sys/fs/cgroup/freezer$(grep freezer /proc/$(pgrep -xo kube-proxy)/cgroup | cut -d: -f3)/freezer.state"
    " 2>/dev/null")

# The Flannel DaemonSet runs only on nodes with the label lab/flannel=yes.
FLANNEL_ON: JSON = {"metadata": {"labels": {"lab/flannel": "yes"}}}
FLANNEL_OFF: JSON = {"metadata": {"labels": {"lab/flannel": None}}}


class Trial:

    def __init__(self, t: Test, case: Case, script: str) -> None:
        self.t, self.case, self.script = t, case, script
        self.lab = Lab.from_site(t)
        self.node = self.lab.node

    def run(self) -> None:
        t, node = self.t, self.node
        t.log(self.case.question)
        with t.step("set the conditions", node=node):
            apply(t, self.lab, self.case.conditions, self.script)
            self._start_background()
        for unit in ("kubelet", "containerd", "flannel-first"):
            node.collect(f"journal-{unit}.log", f"journalctl -b -u {unit} -o short-monotonic --no-pager")
        node.collect("journal-kernel.log", "journalctl -b -k -o short-monotonic --no-pager")
        node.collect("boot-chaos.log",
                     "journalctl -b -t homelab-boot-chaos --no-pager; cat /var/log/homelab-boot-chaos.log 2>/dev/null")

        with t.step("the node settles", node=node):
            # The reboot occurs also if the node does not settle.
            t.wait.until(lambda: self.settled() and self.programmed(),
                         timeout=SETTLE_MAX,
                         interval=30,
                         what="the node is settled and programmed",
                         on_timeout="return")
        with t.observe(node, *SAMPLERS) as obs:
            with t.step("reboot the node", node=node):
                boot = node.reboot(via=reboot.Command(OPERATOR_SCRIPT), timeout="20m")
                returned = time.monotonic()
                t.wait.until(lambda: t.k8s.boot_id(node) == boot.new_boot_id,
                             timeout="30m",
                             interval=2,
                             what="the API reports the new boot")
            with t.step("the node recovers", node=node):
                recovered, stalled = self._watch(returned)
        self._check(recovered, stalled)
        self._metrics(recovered, obs)

    def settled(self) -> bool:
        """The API reports the current boot of the node, the node is Ready, Flannel is up, and each pod
        on the node runs and is ready."""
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
        """kube-proxy has a KUBE-SVC chain for each Service endpoint (plus or minus 20, because of the
        churn)."""
        expected = sum(1 for e in self.t.k8s.list("v1", "Endpoints", all_namespaces=True)
                       if e.str("subsets", 0, "addresses", 0, "ip", default=""))
        chains = self.node.run("iptables-save -t nat | grep -c '^:KUBE-SVC-'", timeout=120, check=False).stdout.strip()
        return chains.isdigit() and abs(int(chains) - expected) <= 20

    def stalled(self) -> bool:
        """Flannel is not ready STALL_AFTER seconds after the boot starts. A node that does not answer
        also counts as stalled."""
        cmd = f'test -s {SUBNET_ENV} || [ "$(cut -d. -f1 /proc/uptime)" -lt {STALL_AFTER} ]'
        try:
            return not self.node.run(cmd, timeout=10, check=False).ok
        except Exception:
            return True

    def _watch(self, returned: float) -> tuple[float | None, bool]:
        """Watch until the node settles (return the seconds since the reboot returned), until
        TRIAL_MAX seconds pass, or until Flannel stalls."""
        end = self.t.wait.until(lambda: "settled" if self.settled() else "stalled" if self.stalled() else None,
                                timeout=TRIAL_MAX,
                                interval=5,
                                what="the node settles",
                                on_timeout="return")
        if end == "stalled":
            self.t.log(f"STALL: Flannel is not ready {STALL_AFTER // 60} min after the boot; the trial ends early")
            return None, True
        return (time.monotonic() - returned if end else None), False

    def _check(self, recovered: float | None, stalled: bool) -> None:
        t, node = self.t, self.node
        if recovered is not None:
            # This ends the disrupted state of the node. Then the run can reboot a node again.
            t.wait.node_ready(node, timeout="2m", on_timeout="return")
        not_running = {p.name: p.state for p in t.k8s.pods(node=node) if not p.running}
        t.check(f"all pods run within {TRIAL_MAX}s of the reboot",
                recovered is not None,
                node=node,
                evidence={
                    "after": recovered,
                    "not running": not_running
                })
        t.check(f"no STALL (Flannel is ready within {STALL_AFTER // 60} min of the boot)", not stalled, node=node)
        frozen = node.run(KUBE_PROXY_FROZEN, check=False).stdout.strip()
        mounts = node.run("grep -c flannel-startup-hold /proc/self/mountinfo", check=False).stdout.strip()
        t.check("end state: kube-proxy is not frozen", frozen in ("THAWED", ""), node=node, evidence=frozen)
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
        """Start the tasks that run during the reboot. Each task runs in its own thread until the trial
        ends."""
        t, node, conditions = self.t, self.node, self.case.conditions
        old_boot = t.k8s.boot_id(node)
        if delay := conditions.flannel_delay:
            # The undo puts the label back if the run stops.
            t.k8s.patch("v1", "Node", node.name, FLANNEL_OFF, undo=FLANNEL_ON)
            t.background("keep-flannel-off",
                         lambda stop: self._after_new_boot(old_boot, delay, stop, self._allow_flannel))
        else:
            t.k8s.patch("v1", "Node", node.name, FLANNEL_ON, undo=False)
        if conditions.delete_kube_proxy_while_held:
            t.background("delete-kube-proxy",
                         lambda stop: self._after_new_boot(old_boot, 0, stop, self._delete_kube_proxy))
        if conditions.delete_pods_before_flannel:
            t.background("delete-pods-before-flannel",
                         lambda stop: self._after_new_boot(old_boot, 45, stop, self._delete_work_pods))
        if every := conditions.endpoint_churn_every:
            t.background("churn", lambda stop: churn(t, every, stop))

    def _after_new_boot(self, old_boot: str, delay: float, stopping: threading.Event, action: Callable[[],
                                                                                                       None]) -> None:
        if self.t.wait.new_boot(self.node, old_boot, interval=1, stopping=stopping) and not stopping.wait(delay):
            action()

    def _allow_flannel(self) -> None:
        self.t.k8s.patch("v1", "Node", self.node.name, FLANNEL_ON, undo=False)
        self.t.log(f"Flannel can run on {self.node.name} again")

    def _delete_kube_proxy(self) -> None:
        """Delete kube-proxy 3 s after it starts in the new boot (while the startup script holds it
        frozen)."""
        self.t.wait.until(lambda: self.node.run("pgrep -x kube-proxy", check=False).ok,
                          timeout="10m",
                          interval=1,
                          what="kube-proxy starts")
        time.sleep(3)
        for pod in self.t.k8s.pods("kube-system", selector="k8s-app=kube-proxy", node=self.node):
            self.t.k8s.delete("v1", "Pod", pod.name, namespace="kube-system")

    def _delete_work_pods(self) -> None:
        """Delete four work pods while the pods still wait for Flannel."""
        for pod in self.t.k8s.pods(NS, node=self.node, name=r"^work-(10|11|12|13)-"):
            self.t.k8s.delete("v1", "Pod", pod.name, namespace=NS)


def churn(t: Test, every: float, stopping: threading.Event) -> None:
    """Restart the next backend Deployment (rolling) each `every` seconds. Thus the node must program
    the Service endpoints again and again."""
    names = [
        d.str("metadata", "name")
        for d in t.k8s.list("apps/v1", "Deployment", namespace=NS, label_selector="role=backend")
    ]
    turn = 0
    while names and not stopping.is_set():
        try:
            t.k8s.rollout_restart("Deployment", names[turn % len(names)], NS)
        except Exception as e:  # a restart that races the reboot is not a failure of the trial
            t.log(f"churn: {e}")
        turn += 1
        stopping.wait(every)
