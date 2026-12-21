"""One trial: set the conditions of the case, wait until the node settles, reboot the node, watch
the recovery, and check the result."""

import threading
import time
from typing import Any

import ktest_api

from ktest import Observation, Test

from .cases import Case
from .conditions import SETTLE_MAX, SUBNET_ENV, TRIAL_MAX, Lab, apply, disarm
from .load import NS

SAMPLERS = ("xtables_lock", "cni_exec", "pressure", "kube_proxy")
STALL_AFTER = 20 * 60  # seconds. If Flannel is not ready at this time after the boot starts, the trial ends.

# The platform operator of the lab controls the power of the node. The script is in the directory of
# the site file of the lab. It waits until no other operation uses the node. Then the operator
# reboots the node.
OPERATOR_SCRIPT = "./reboot-via-operator.sh"

KUBE_PROXY_FROZEN = (
    "cat /sys/fs/cgroup/freezer$(grep freezer /proc/$(pgrep -xo kube-proxy)/cgroup | cut -d: -f3)/freezer.state"
    " 2>/dev/null"
)

HOLD = "flannel-startup-hold"  # the startup script mounts files of /run/flannel-startup-hold over the plugins
PORTMAP = "/opt/cni/bin/portmap"

# The Flannel DaemonSet runs only on nodes with the label lab/flannel=yes.
FLANNEL_LABEL = "lab/flannel"


class Trial:
    def __init__(self, t: Test, case: Case, script: str) -> None:
        self.t, self.case, self.script = t, case, script
        self.lab = Lab.from_test(t)
        self.node = self.lab.node

    def _operator_reboot(self) -> None:
        """Start the reboot through the platform operator (OPERATOR_SCRIPT), with KTEST_NODE and
        KTEST_BOOT_ID."""
        self.t.shell(
            OPERATOR_SCRIPT, timeout="30m", env={"KTEST_NODE": self.node.name, "KTEST_BOOT_ID": self.node.boot_id()}
        )

    def clean(self) -> None:
        """Idempotent: undo the changes of a trial that are not conditions. Set the Flannel label
        again, and remove the boot chaos runner. The conditions stay: each trial sets all of them."""
        self.t.k8s.set_labels("v1", "Node", self.node.name, {FLANNEL_LABEL: "yes"})
        disarm(self.node)

    def others_not_ready(self) -> list[str]:
        """The names of the other nodes that are not Ready."""
        down = []
        others = self.t.nodes.others(self.node)
        if others is None:
            raise RuntimeError(f"{self.node.name} is not in the inventory")
        for other in others:
            status = self.t.k8s.node(other)
            if status is None or not status.ready:
                down.append(other.name)
        return down

    def run(self) -> None:
        t, node = self.t, self.node
        with t.step("clean up leftovers", node=node):
            self.clean()
        try:
            self._run()
        finally:
            with t.step("cleanup", node=node):
                self.clean()

    def _run(self) -> None:
        t, node = self.t, self.node
        t.log(self.case.question)
        with t.step("set the conditions", node=node):
            apply(t, self.lab, self.case.conditions, self.script)
            self._start_background()
        for unit in ("kubelet", "containerd", "flannel-first"):
            t.collect(node, f"journal-{unit}.log", f"journalctl -b -u {unit} -o short-monotonic --no-pager")
        t.collect(node, "journal-kernel.log", "journalctl -b -k -o short-monotonic --no-pager")
        t.collect(
            node,
            "boot-chaos.log",
            "journalctl -b -t homelab-boot-chaos --no-pager; cat /var/log/homelab-boot-chaos.log 2>/dev/null",
        )

        with t.step("the node settles", node=node):
            # The reboot occurs also if the node does not settle.
            t.wait.until(
                lambda: self.settled() and self.programmed(),
                timeout=SETTLE_MAX,
                interval=30,
                what="the node is settled and programmed",
                check=False,
            )
        down = self.others_not_ready()
        if not t.check("the other nodes are Ready before the reboot", not down, node=node, evidence={"down": down}):
            return
        with t.observe(node, *SAMPLERS) as obs:
            with t.step("reboot the node", node=node):
                boot = node.reboot(via=self._operator_reboot, timeout="20m")
                returned = time.monotonic()
                t.wait.until(
                    lambda: getattr(t.k8s.node(node), "boot_id", "") == boot.new_boot_id,
                    timeout="30m",
                    interval=2,
                    what="the API reports the new boot",
                )
            with t.step("the node recovers", node=node):
                recovered, stalled = self._watch(returned)
        self._check(recovered, stalled)
        self._metrics(recovered, obs)

    def settled(self) -> bool:
        """Return True if the API reports the current boot of the node, the node is Ready, Flannel is
        up, and each pod on the node runs and is ready."""
        try:
            boot_id = self.node.boot_id()
            if not self.lab.flannel_ready():
                return False
        except (ktest_api.Unreachable, ktest_api.WaitTimeout):
            return False  # the node does not answer yet: it has not settled
        status = self.t.k8s.node(self.node)
        pods = self.t.k8s.pods(node=self.node)
        if status is None or status.boot_id != boot_id or not status.ready:
            return False
        return bool(pods) and all(p.running for p in pods)

    def programmed(self) -> bool:
        """Return True if kube-proxy has a KUBE-SVC chain for each Service endpoint (plus or minus 20,
        because of the churn)."""
        expected = sum(1 for e in self.t.k8s.list("v1", "Endpoints", all_namespaces=True) if has_address(e))
        chains = self.node.run(
            "iptables-save -t nat | grep -c '^:KUBE-SVC-'", timeout=120, check=False, sudo=True
        ).stdout.strip()
        return chains.isdigit() and abs(int(chains) - expected) <= 20

    def stalled(self) -> bool:
        """Return True if Flannel is not ready STALL_AFTER seconds after the boot starts. Also return
        True if the node does not answer."""
        cmd = f'test -s {SUBNET_ENV} || [ "$(cut -d. -f1 /proc/uptime)" -lt {STALL_AFTER} ]'
        try:
            return not self.node.run(cmd, timeout=10, check=False, sudo=True).ok
        except (ktest_api.Unreachable, ktest_api.WaitTimeout):
            return True  # the node does not answer: count it as stalled

    def _watch(self, returned: float) -> tuple[float | None, bool]:
        """Watch the node until it settles, until TRIAL_MAX seconds pass, or until Flannel stalls.
        Return the seconds from the end of the reboot until the node settles, and the stall flag."""
        end = self.t.wait.until(
            lambda: "settled" if self.settled() else "stalled" if self.stalled() else None,
            timeout=TRIAL_MAX,
            interval=5,
            what="the node settles",
            check=False,
        )
        if end == "stalled":
            self.t.log(f"STALL: Flannel is not ready {STALL_AFTER // 60} min after the boot; the trial ends early")
            return None, True
        return (time.monotonic() - returned if end else None), False

    def _check(self, recovered: float | None, stalled: bool) -> None:
        t, node = self.t, self.node
        if recovered is not None:
            t.wait.node_ready(node, timeout="2m", check=False)
        not_running = {p.name: p.state for p in t.k8s.pods(node=node) if not p.running}
        t.check(
            f"all pods run within {TRIAL_MAX}s of the reboot",
            recovered is not None,
            node=node,
            evidence={"after": recovered, "not running": not_running},
        )
        t.check(f"no STALL (Flannel is ready within {STALL_AFTER // 60} min of the boot)", not stalled, node=node)
        frozen = node.run(KUBE_PROXY_FROZEN, check=False, sudo=True).stdout.strip()
        mounts = node.mounts()
        holds = [m.mount_point for m in mounts if HOLD in f"{m.root} {m.mount_point} {m.source}"]
        t.check("end state: kube-proxy is not frozen", frozen in ("THAWED", ""), node=node, evidence=frozen)
        t.check("end state: no hold mounts", not holds, node=node, evidence=holds)
        t.check(
            "end state: portmap is the real plugin",
            not any(m.mount_point == PORTMAP for m in mounts),
            node=node,
        )

    def _metrics(self, recovered: float | None, obs: Observation) -> None:
        t, node = self.t, self.node
        if recovered is not None:
            t.metric("all_pods_running_after_reboot", recovered, unit="s", node=node)
        ready = node.run(
            f"echo $(( $(stat -c %Y {SUBNET_ENV}) - $(awk '/^btime/{{print $2}}' /proc/stat) ))", check=False, sudo=True
        )
        if ready.ok and ready.stdout.strip().isdigit():
            t.metric("flannel_ready_after_boot", float(ready.stdout), unit="s", node=node)
        lock = obs.summary("xtables_lock", node)
        if lock.records:
            t.metric("xtables_lock_held_seconds", lock.held_seconds, unit="s", node=node)
            t.metric("xtables_lock_max_waiters", lock.max_waiters, node=node)

    def _start_background(self) -> None:
        """Start the tasks that run during the reboot. Each task runs in its own thread until the trial
        ends."""
        t, node, conditions = self.t, self.node, self.case.conditions
        if delay := conditions.flannel_delay:
            # If the trial stops before the release, the cleanup sets the label again.
            t.k8s.set_labels("v1", "Node", node.name, {FLANNEL_LABEL: None})
            t.after_new_boot("keep-flannel-off", node, self._allow_flannel, delay=delay)
        else:
            t.k8s.set_labels("v1", "Node", node.name, {FLANNEL_LABEL: "yes"})
        if conditions.delete_kube_proxy_while_held:
            t.after_new_boot("delete-kube-proxy", node, self._delete_kube_proxy)
        if conditions.delete_pods_before_flannel:
            t.after_new_boot("delete-pods-before-flannel", node, self._delete_work_pods, delay=45)
        if every := conditions.endpoint_churn_every:
            t.background("churn", lambda stop: churn(t, every, stop))

    def _allow_flannel(self) -> None:
        self.t.k8s.set_labels("v1", "Node", self.node.name, {FLANNEL_LABEL: "yes"})
        self.t.log(f"Flannel can run on {self.node.name} again")

    def _delete_kube_proxy(self) -> None:
        """Delete kube-proxy 3 s after it starts in the new boot (while the startup script holds it
        frozen)."""
        self.t.wait.until(
            lambda: bool(self.node.processes(r"^kube-proxy$")),
            timeout="10m",
            interval=1,
            what="kube-proxy starts",
        )
        time.sleep(3)
        for pod in self.t.k8s.pods("kube-system", label_selector="k8s-app=kube-proxy", node=self.node):
            self.t.k8s.delete("v1", "Pod", pod.name, namespace="kube-system", ignore_not_found=True)

    def _delete_work_pods(self) -> None:
        """Delete four work pods while the pods still wait for Flannel."""
        for pod in self.t.k8s.pods(NS, node=self.node, name=r"^work-(10|11|12|13)-"):
            self.t.k8s.delete("v1", "Pod", pod.name, namespace=NS, ignore_not_found=True)


def churn(t: Test, every: float, stopping: threading.Event) -> None:
    """Restart the next backend Deployment (rolling) each `every` seconds. Thus the node must program
    the Service endpoints again and again."""
    names = [d.name for d in t.k8s.workloads("Deployment", namespace=NS, label_selector="role=backend")]
    turn = 0
    while names and not stopping.is_set():
        try:
            t.k8s.rollout_restart("Deployment", names[turn % len(names)], NS)
        except ktest_api.Error as e:  # a restart can fail during the reboot. This is not a failure of the trial.
            t.log(f"churn: {e}")
        turn += 1
        stopping.wait(every)


def has_address(endpoints: dict[str, Any]) -> bool:
    """True if the Endpoints object has a ready address in its first subset."""
    subsets = endpoints.get("subsets") or [{}]
    addresses = subsets[0].get("addresses") or [{}]
    return bool(addresses[0].get("ip"))
