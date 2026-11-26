"""One trial: set up the conditions, wait for a settled node, reboot it, watch
it come back, and measure the boot (the lab's trial.sh + ab-scale.sh +
measure-boot.sh). A test drives the phases through Trial and judges the
TrialResult with its expect_* methods."""

import re
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import Any

from ktest import Background, Observation, Test
from ktest.kube_proxy import programmed
from ktest.reboots import MeasuredReboot, node_settled, reboot_and_watch

from . import background, report
from .conditions import Conditions, Harness, apply
from .lab import SUBNET_ENV, Lab
from .load import NS

SAMPLERS = ("xtables_lock", "cni_exec", "pressure", "kube_proxy")

# A boot "stalls" when Flannel is still not ready this long after it started (the lab's STALL rule).
STALL_AFTER = 20 * 60
STALL = f"no STALL (Flannel ready within {STALL_AFTER // 60} min of boot)"

# Metrics that count things; every other boot number is in seconds.
COUNTS = ("syncs", "dels", "queued")


@dataclass
class TrialResult:
    """What one trial observed and measured."""

    t: Test
    lab: Lab
    harness: Harness
    pre_reboot: dict[str, Any] = field(default_factory=dict)
    settled_after: float | None = None  # s from the reboot returning to every pod Running
    stalled: bool = False  # Flannel not ready STALL_AFTER s into the boot
    measure_boot_output: str = ""
    numbers: dict[str, float | None] = field(default_factory=dict)
    end_state: dict[str, str] = field(default_factory=dict)
    summary: dict[str, Any] = field(default_factory=dict)
    samplers: dict[str, Any] = field(default_factory=dict)
    reboot: MeasuredReboot | None = None

    def expect_all_pods_running(self, within: float | None = None) -> bool:
        """Every pod on the node is Running with all containers ready before the watch ended."""
        if self.t.dry_run:
            return True
        if self.reboot is None:
            return self.t.check("all pods running after the reboot", False, node=self.lab.node, evidence="no reboot happened")
        if within is None:
            name = f"all pods running before the watch ended ({self.harness.trial_max:.0f}s window)"
        else:
            name = f"all pods running within {within:.0f}s of the reboot"
        return self.reboot.expect_recovered(within, name=name)

    def expect_no_stall(self) -> bool:
        """Flannel became ready within STALL_AFTER s of boot."""
        if self.t.dry_run:
            return True
        if self.reboot is None:
            return self.t.check(STALL, False, node=self.lab.node, evidence="no reboot happened")
        return self.reboot.expect_not_aborted(STALL)

    def expect_clean_end_state(self) -> bool:
        """The startup script left nothing behind: kube-proxy is not frozen, its hold mounts are gone, and
        /opt/cni/bin/portmap is the real plugin again. (Its pending release timers are its dead man's
        switch and are allowed.)"""
        if self.t.dry_run:
            return True
        state, node = self.end_state, self.lab.node
        thawed = self.t.check("end state: kube-proxy not frozen", state.get("kube-proxy") in ("THAWED", ""), node=node, evidence=state)
        unmounted = self.t.check("end state: no hold mounts", state.get("hold-mounts") == "0", node=node, evidence=state)
        real_portmap = state.get("portmap") == "real" and state.get("elf") == "ELF"
        portmap = self.t.check("end state: portmap is the real plugin", real_portmap, node=node, evidence=state)
        return thawed and unmounted and portmap


class Trial:
    """One trial, in the three phases a test calls in order:

        trial = Trial(t, script, lab_label="envapi-late240-chaoskill9-c5-hp8")
        trial.set_up(CONDITIONS)   # the conditions, the Flannel label, the background disruptions
        result = trial.reboot()    # settle, reboot, watch recovery (node samplers and churn running)
        trial.measure(result)      # time the boot, then stop churn and samplers; end state, metrics

    `script` is the startup script version under test. `lab_label` is the lab's name for this combination
    of conditions: it prefixes the side logs and is how the results are matched with the lab's runs."""

    def __init__(self, t: Test, script: str, lab_label: str, harness: Harness = Harness()) -> None:
        self.t = t
        self.script = script
        self.label = lab_label
        self.harness = harness
        self.lab = Lab(t, lab_label)
        self.conditions = Conditions()
        self._churn: Background | None = None
        self._observation: Observation | None = None
        self._open = ExitStack()

    def set_up(self, conditions: Conditions) -> None:
        """Apply the conditions and start what runs in the background during the reboot."""
        t, lab, c = self.t, self.lab, conditions
        self.conditions = c
        t.log(f"trial {self.label} script={self.script} {c} {self.harness}")
        with t.step("conditions", node=lab.node):
            apply(t, lab, c, self.harness, self.script)

        old_boot = t.k8s.boot_id(lab.node)
        if c.flannel_delay:
            # The label comes back whatever happens: the undo restores it if the run dies.
            t.k8s.patch("v1", "Node", lab.node.name, {"metadata": {"labels": {"lab/flannel": None}}},
                        undo_patch={"metadata": {"labels": {"lab/flannel": "yes"}}})
            t.background(background.keep_flannel_off, lab, c.flannel_delay, old_boot, name="keep-flannel-off")
        else:
            t.k8s.patch("v1", "Node", lab.node.name, {"metadata": {"labels": {"lab/flannel": "yes"}}})
        if c.delete_kube_proxy_while_held:
            t.background(background.delete_kube_proxy_while_held, lab, old_boot, name="delete-kube-proxy")
        if c.delete_pods_before_flannel:
            t.background(background.delete_pods_before_flannel, lab, old_boot, name="delete-pods-before-flannel")
        if c.endpoint_churn_every:
            self._churn = t.background(background.churn_endpoints, lab, c.endpoint_churn_every, name="churn")
        if c.delete_pods_after_flannel:
            t.background(background.delete_pods_after_flannel, lab, old_boot, name="delete-pods-after-flannel")
        report.register_collectors(lab)

    def reboot(self) -> TrialResult:
        """Settle, reboot, watch the node recover. The node samplers run from here to the end of measure()."""
        result = TrialResult(self.t, self.lab, self.harness)
        if self.lab.observe:
            self._observation = self._open.enter_context(self.t.observe(self.lab.node, *SAMPLERS))
        chaos = self.conditions.chaos
        chaos_reboots_again = chaos is not None and chaos.reboots
        _settle_reboot_and_watch(result, chaos_reboots_again)
        return result

    def measure(self, result: TrialResult) -> None:
        """Time the boot (measure-boot.sh), stop the churn and the samplers, then read the end state and
        record the metrics."""
        t, lab = self.t, self.lab
        if not t.dry_run:
            with t.step("measure", node=lab.node):
                _wait_for_flannel(result)
                result.measure_boot_output = report.measure_boot(lab)
        # The lab stopped the churn as soon as the reboot and its measurement were done.
        if self._churn is not None:
            self._churn.stop()
        self._open.close()
        if self._observation is not None:
            result.samplers = report.sampler_summaries(lab, self._observation)
        if t.dry_run:
            return
        result.end_state = report.end_state(lab)
        result.summary = report.run_summary(lab, result.pre_reboot)
        _record_metrics(result)


def settled(lab: Lab) -> bool:
    """The node is settled: the API reports its current boot, it is Ready, Flannel wrote subnet.env, and every
    pod on it is Running with all containers ready. (lab: ab-run.sh settled())"""
    return node_settled(lab.t, lab.node, files=[SUBNET_ENV])


def flannel_late(lab: Lab, chaos_reboots_again: bool) -> bool:
    """Flannel is still not ready STALL_AFTER s into the boot. A node that does not answer counts as late,
    unless the chaos reboots it again (then it is expected to be away)."""
    cmd = f'if test -s {SUBNET_ENV} || [ "$(cut -d. -f1 /proc/uptime)" -lt {STALL_AFTER} ]; then echo fine; else echo late; fi'
    try:
        answer = lab.node.read(cmd, timeout=10)
    except Exception:
        return not chaos_reboots_again
    return answer.stdout.strip() == "late"


def _settle_reboot_and_watch(result: TrialResult, chaos_reboots_again: bool) -> None:
    """Wait until the node is settled and kube-proxy has programmed every Service (at most settle_max s,
    checking every 30 s), record the state before the reboot, reboot, then watch every 5 s (pod states every
    30 s) until the node is settled again or trial_max s have passed since the API reported the new boot.
    A stall ends the watch early. (lab: ab-scale.sh, or ab-scale-reboot.sh when the chaos reboots again)"""
    t, lab, harness, node = result.t, result.lab, result.harness, result.lab.node

    def before_reboot() -> dict[str, Any]:
        kube_proxy = programmed(t, node)
        was_settled = settled(lab)
        nat = node.read("iptables-save -t nat | wc -l", timeout=120).stdout.strip()
        pre = {
            "settled": was_settled,
            "programmed": kube_proxy.detail,
            "nat_lines": nat,
            "pods": len(t.k8s.pods(node=node)),
            "services": len(t.k8s.list("v1", "Service", namespace=NS)),
        }
        t.log(f"Services with endpoints vs {node.name} KUBE-SVC chains: {kube_proxy.detail}")
        if was_settled:
            t.log(f"pre-reboot: settled; nat lines: {nat}; pods: {pre['pods']}; services: {pre['services']}")
        else:
            t.log(f"pre-reboot: NOT settled; nat lines: {nat}; pods: {pre['pods']}; services: {pre['services']}")
        t.check("node settled and programmed before the reboot", was_settled and kube_proxy.ok, severity="warn", node=node, evidence=pre)
        return pre

    def settled_and_programmed() -> bool:
        if not settled(lab):
            return False
        return programmed(t, node).ok

    watched = reboot_and_watch(
        t, node,
        ready=lambda: settled(lab),
        what="ALL PODS RUNNING",  # the lab's line, which compare_lab.py reads on both sides
        settle_ready=settled_and_programmed,
        settle_max=harness.settle_max,
        within=harness.trial_max,
        before_reboot=before_reboot,
        abort=lambda: flannel_late(lab, chaos_reboots_again),
        abort_message=f"STALL: Flannel not ready {STALL_AFTER // 60} min after boot; ending the run early",
    )
    result.reboot = watched
    result.pre_reboot = watched.before
    if t.dry_run:
        return
    result.stalled = watched.aborted
    result.settled_after = watched.recovered_after


def _wait_for_flannel(result: TrialResult) -> None:
    """Unless the boot stalled, give Flannel until the end of the watch window to write subnet.env, so the
    boot is measured with Flannel up."""
    if result.stalled or result.reboot is None:
        return
    while time.monotonic() <= result.reboot.window_end:
        if result.lab.flannel_ready():
            return
        time.sleep(10)


def _record_metrics(result: TrialResult) -> None:
    t, lab = result.t, result.lab
    node = lab.node
    result.numbers = report.boot_numbers(result.measure_boot_output)
    result.numbers["all_pods_running_after_reboot"] = result.settled_after
    for name, value in result.numbers.items():
        if value is None:
            continue
        if any(word in name for word in COUNTS):
            t.metric(name, value, node=node)
        else:
            t.metric(name, value, unit="s", node=node)
    if result.numbers["flannel_ready"] is not None:
        trace = report.cni_trace_summary(lab)
        found = re.search(r"CNI iptables commands before Flannel ready = (\d+)", trace)
        if found:
            t.metric("cni_iptables_before_flannel_ready", float(found.group(1)), node=node)
    t.metric("failed_cni_dels", result.summary.get("failed_cni_dels", 0), node=node)
    t.metric("terminating_at_end", result.summary.get("terminating_at_end", 0), node=node)
    lock = result.samplers.get("xtables_lock") or {}
    if lock:
        t.metric("xtables_lock_held_seconds", lock.get("held_seconds", 0), unit="s", node=node)
        t.metric("xtables_lock_max_waiters", lock.get("max_waiters", 0), node=node)
        t.metric("xtables_lock_waiting_seconds", lock.get("waiting_seconds", 0), unit="s", node=node)
    execs = result.samplers.get("cni_exec") or {}
    if execs:
        t.metric("cni_iptables_processes", execs.get("processes", 0), node=node)
        t.metric("cni_iptables_max_concurrent", execs.get("max_concurrent", 0), node=node)
