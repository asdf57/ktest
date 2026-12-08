"""What a trial sets up before the reboot (trial.sh's label parts) as named options. apply() sets them in
trial.sh's order with the same plays and variables; options that are off are switched off explicitly."""

import os
import re
from dataclasses import dataclass
from enum import Enum

from ktest import JSON, BootCommand, Json, PlayToggle, Test

from .lab import Lab
from .load import NS, hostport_daemonset, work_load


class Chaos(Enum):
    """One disruption in the new boot: the command byte for byte as trial.sh passed it to the boot_chaos play."""

    KILL_HOLD_SCRIPT = BootCommand(70, 'pkill -KILL -f "sbin/flannel-first\\$"')
    """SIGKILL the hold script (flannel-first) 70 s into the boot."""

    RESTART_HOLD_SERVICE = BootCommand(70, 'systemctl restart flannel-first')
    """restart the flannel-first service 70 s into the boot."""

    STOP_START_HOLD_SERVICE_LOOP = BootCommand(55, 'for i in 1 2 3 4 5 6 7 8; do systemctl stop flannel-first; sleep 2; systemctl start flannel-first; sleep 2; systemctl kill -s KILL flannel-first; sleep 2; systemctl start flannel-first; sleep 2; done')
    """from 55 s: stop/start/kill/start the flannel-first service 8 times."""

    RESTART_KUBELET_WHILE_SETTLING = BootCommand(20, 'until [ -s /run/flannel/subnet.env ]; do sleep 0.2; done; sleep 3; systemctl restart kubelet')
    """restart kubelet 3 s after Flannel is ready."""

    RESTART_CONTAINERD_WHILE_SETTLING = BootCommand(20, 'until [ -s /run/flannel/subnet.env ]; do sleep 0.2; done; sleep 3; systemctl restart containerd')
    """restart containerd 3 s after Flannel is ready."""

    REMOVE_HELD_KUBE_PROXY_CONTAINER = BootCommand(70, 'timeout 120 crictl rm -f $(crictl ps -q --name "^kube-proxy\\$"); logger -t homelab-boot-chaos "crictl rm of the frozen kube-proxy: rc=$?"')
    """crictl rm -f the (frozen) kube-proxy container 70 s into the boot."""

    REMOVE_KUBE_PROXY_CONTAINER_WHILE_SETTLING = BootCommand(20, 'until [ -s /run/flannel/subnet.env ]; do sleep 0.2; done; sleep 4; timeout 120 crictl rm -f $(crictl ps -q --name "^kube-proxy\\$"); logger -t homelab-boot-chaos "crictl rm of kube-proxy: rc=$?"')
    """crictl rm -f the kube-proxy container 4 s after Flannel is ready."""

    KILL_FLANNELD_BEFORE_READY = BootCommand(20, 'n=0; until [ -s /run/flannel/subnet.env ] || [ $n -ge 3 ]; do pkill -KILL -x flanneld && n=$((n+1)); sleep 2; done; logger -t homelab-boot-chaos "killed flanneld $n times"')
    """SIGKILL flanneld up to 3 times before it is ready."""

    DELETE_HOLD_SCRIPT_THEN_KILL = BootCommand(70, 'cp -a /usr/local/sbin/flannel-first /root/flannel-first.keep; rm -f /usr/local/sbin/flannel-first; systemctl kill -s KILL flannel-first; sleep 700; mv /root/flannel-first.keep /usr/local/sbin/flannel-first')
    """delete the hold script from disk and SIGKILL the service (put back after 700 s)."""

    CLOCK_JUMP = BootCommand(60, 'L=/var/log/homelab-boot-chaos.log; t() { systemctl show -p NextElapseUSecMonotonic --value $(systemctl list-units --all --no-legend "flannel-startup-hold-release-*.timer" | awk "{print \\$1}") | tr "\\n" " "; }; echo "== clockjump uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%T) timers due: $(t)" >> $L; date -s "+45 minutes" > /dev/null; sleep 30; echo "forward: uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%T) timers due: $(t)" >> $L; date -s "-90 minutes" > /dev/null; sleep 30; echo "backward: uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%T) timers due: $(t)" >> $L; systemctl restart systemd-timesyncd; sleep 20; echo "resynced: uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%T) synced=$(timedatectl show -p NTPSynchronized --value)" >> $L')
    """move the wall clock +45 min then -90 min, then let NTP resync."""

    CLOCK_JUMP_WITHOUT_NTP = BootCommand(60, 'L=/var/log/homelab-boot-chaos.log; t() { systemctl show -p NextElapseUSecMonotonic --value $(systemctl list-units --all --no-legend "flannel-startup-hold-release-*.timer" | awk "{print \\$1}") | tr "\\n" " "; }; systemctl stop systemd-timesyncd; echo "== clockhold uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%F_%T) timers due: $(t)" >> $L; date -s "+45 minutes" >> $L 2>&1; sleep 30; echo "forward: uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%F_%T) timers due: $(t)" >> $L; date -s "-90 minutes" >> $L 2>&1; sleep 30; echo "backward: uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%F_%T) timers due: $(t)" >> $L; systemctl start systemd-timesyncd; sleep 20; echo "resynced: uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%F_%T) synced=$(timedatectl show -p NTPSynchronized --value)" >> $L')
    """the same clock jumps with timesyncd stopped."""

    OVERWRITE_GATED_PORTMAP = BootCommand(30, 'L=/var/log/homelab-boot-chaos.log; s=/opt/cni/bin/portmap; src=/run/flannel-startup-hold/portmap.real; [ -s $src ] || { echo "== pmwrite: no gate copy, nothing done" >> $L; exit 0; }; cp $src /root/portmap.keep; want=$(sha256sum < /root/portmap.keep); cp -f /root/portmap.keep $s 2>> $L; a=$?; cp /root/portmap.keep $s.new 2>> $L; mv -f $s.new $s 2>> $L; b=$?; rm -f $s.new; install -m 0755 /root/portmap.keep $s 2>> $L; c=$?; echo "== pmwrite uptime $(cut -d. -f1 /proc/uptime): gated=$(mountpoint -q $s && echo yes || echo no) overwrite rc=$a rename rc=$b install rc=$c" >> $L; until [ -s /run/flannel/subnet.env ]; do sleep 1; done; sleep 90; echo "after the hold: uptime $(cut -d. -f1 /proc/uptime) gated=$(mountpoint -q $s && echo yes || echo no) plugin unchanged=$([ "$(sha256sum < $s)" = "$want" ] && echo yes || echo NO) files=$(ls /opt/cni/bin | wc -l)" >> $L; rm -f /root/portmap.keep')
    """try to overwrite/rename/install over the gated portmap plugin 30 s into the boot."""

    KILL_FLANNELD_AFTER_READY = BootCommand(20, 'until [ -s /run/flannel/subnet.env ]; do sleep 0.2; done; sleep 3; pkill -KILL -x flanneld')
    """SIGKILL flanneld 3 s after it is ready."""


@dataclass(frozen=True)
class Conditions:
    """The node and cluster conditions of one trial. Every option is off by default; each description ends
    with its part of the lab label."""

    api_endpoint_direct: bool = False
    """Flannel and Multus reach the API server directly (KUBERNETES_SERVICE_HOST/PORT), not via the ClusterIP. (envapi)"""
    endpoint_churn_every: int | None = None
    """One backend Deployment is rolling-restarted every N s for the whole trial. (cN)"""
    hostport_pods: int | None = None
    """N of the 80 work pods on the node have 4 hostPorts each (None: leave the load as it is). (hpN)"""
    lock_contention_loops: int = 0
    """N synthetic loops contending for the xtables lock from boot. (hN / gN)"""
    lock_contention_decays: bool = False
    """The contention decays as the node's pods come up (target 87 ready sandboxes). (gN)"""
    cpu_hog_loops: int = 0
    """N CPU busy loops from boot, for 10 min (CPU starvation). (hogN)"""
    hostport_daemonset: bool = False
    """A DaemonSet pod with 4 hostPorts on the pod network runs on the node (a drain does not evict it). (dshp)"""
    flannel_delay: int = 0
    """Flannel is kept off the node until N s after the API reports the new boot. (lateN)"""
    delete_kube_proxy_while_held: bool = False
    """The node's kube-proxy pod is deleted 3 s after it starts in the new boot. (kpdel)"""
    delete_pods_before_flannel: bool = False
    """Four work pods (work-10..13) are deleted 45 s after the new boot is reported (pods still waiting for Flannel). (earlydel)"""
    chaos: Chaos | None = None
    """One disruption in the new boot. (chaosNAME)"""


# How long a trial waits and watches (the lab's run-batch.sh limits).
SETTLE_MAX = 120  # SETTLE_MAX_SECONDS: wait this long for a settled, programmed node, then reboot anyway
TRIAL_MAX = 780  # TRIAL_MAX_SECONDS: watch the node this long after the reboot

# Pods on the lab node when it is settled: the 80 work pods plus the system and load pods. Decaying lock
# contention fades out as the node's ready sandboxes approach this number.
SETTLED_SANDBOXES = 87
# How long systemd lets the startup script's unit run (RuntimeMaxSec), as the lab set it: the before-kubelet
# unit (v11 and later; v14 holds at most 600 s) and the older after-kubelet unit.
BEFORE_KUBELET_RUNTIME_MAX = 720
AFTER_KUBELET_RUNTIME_MAX = 3700

FLANNEL_IMAGES = ["ghcr.io/flannel-io/flannel-cni-plugin:v1.9.1-flannel3", "ghcr.io/flannel-io/flannel:v0.28.9"]


def apply(t: Test, lab: Lab, c: Conditions, script: str) -> None:
    """Set every experiment on the node on or off, in the lab's order (trial.sh before ab-scale.sh).
    No undo: every trial sets every experiment, and the node stays as the last trial left it."""
    exp, work, node = lab.experiments, lab.lab_dir, lab.node
    kubectl = {"KUBECTL": lab.kubectl}
    # The previous trial may have left the node rebooting: wait until it answers (at most 10 min).
    t.wait.until(node.reachable, timeout=600, interval=5, what=f"{node.name} answers over SSH")
    if lab.refresh_credentials:
        # Runner shells keep the SSH certificate fetched at startup (24 h); refresh it every trial.
        t.shell(lab.refresh_credentials, timeout=120, check=True)
    # Experiments of earlier trials that the final ones never turned on are switched off, as trial.sh did.
    PlayToggle(f"{exp}/boot_delay/play.yml").set(t, node, False)
    decay_target = 0  # 0: the contention does not decay
    if c.lock_contention_decays:
        decay_target = SETTLED_SANDBOXES
    PlayToggle(f"{exp}/lock_contention/play.yml").set(t, node, c.lock_contention_loops > 0, {
        "lock_contention_loops": c.lock_contention_loops, "lock_contention_decay_target": decay_target})
    # containerd_wipe is the lab's prod boot flow: always installed, prefetching Flannel's and the pause image.
    prefetch: JSON = {"containerd_wipe_prefetch": True, "containerd_wipe_prefetch_images": [*FLANNEL_IMAGES, "registry.k8s.io/pause:3.6"]}
    PlayToggle(f"{exp}/containerd_wipe/play.yml").set(t, node, True, prefetch)
    PlayToggle(f"{exp}/api_endpoint_env/play.yml", localhost=True).set(
        t, node, c.api_endpoint_direct, {"api_endpoint_host": lab.api_host, "api_endpoint_port": 6443}, env=kubectl)
    PlayToggle(f"{work}/multus_readiness/play.yml", localhost=True).set(t, node, False, env=kubectl)
    gate = node.read('grep -o "readinessindicatorfile[^,]*" /etc/cni/net.d/00-multus.conf || echo no-readiness-gate').stdout.strip()
    lab.note("cni-gate.log", f"multus conf on {node.name}: {gate}")
    # Leaked pod-IP reservations from the previous boot would starve this trial; release them.
    PlayToggle(f"{exp}/ipam_gc/play.yml").run(t, node, "run")
    # The startup script: off for script "none"; otherwise its before-kubelet unit (v11 and later) or the
    # older after-kubelet one (v10 and earlier). The after-kubelet play is also the one that removes the script.
    after_kubelet_play = PlayToggle(f"{exp}/flannel_first/play.yml")
    if script == "none":
        after_kubelet_play.set(t, node, False)
    else:
        path = os.path.join(lab.script_dir, f"guard-{script}")
        if not t.dry_run and not os.path.exists(path):
            raise FileNotFoundError(path)
        if _version(script) >= 11:
            PlayToggle(f"{work}/flannel_first_v11/play.yml").set(t, node, True, {
                "flannel_first_script": path, "flannel_first_runtime_max_seconds": BEFORE_KUBELET_RUNTIME_MAX})
        else:
            after_kubelet_play.set(t, node, True, {
                "flannel_first_script": path, "flannel_first_needs_jq": True,
                "flannel_first_runtime_max_seconds": AFTER_KUBELET_RUNTIME_MAX})
    PlayToggle(f"{work}/multus_atomic_install/play.yml", localhost=True).set(t, node, True, env=kubectl)
    PlayToggle(f"{work}/cni_conf_remove/play.yml").set(t, node, False)
    if c.hostport_pods is not None:
        # Changes the lab's long-lived load (not created by this run): no undo, as in trial.sh.
        t.k8s.apply(work_load(node.name, 80, c.hostport_pods, "work"), undo=False)
    PlayToggle(f"{work}/exec_trace/play.yml").set(t, node, True)
    PlayToggle(f"{work}/cpu_hog/play.yml").set(t, node, c.cpu_hog_loops > 0, {"cpu_hog_loops": c.cpu_hog_loops})
    PlayToggle(f"{work}/uncordon_after_flannel/play.yml").set(t, node, False)
    if c.hostport_daemonset:
        t.k8s.apply(hostport_daemonset(node.name), undo=False)
        # trial.sh: `kubectl rollout status ds/hostport-ds --timeout=300s >/dev/null` - the result was not
        # checked, the trial went on either way (e.g. the node still loaded by the previous trial's contention).
        try:
            t.wait.until(lambda: _daemonset_ready(t), timeout=300, interval=5, what="hostport-ds rolled out")
        except TimeoutError:
            t.log("hostport-ds not rolled out after 300 s; going on, as trial.sh did")
    elif t.k8s.get("apps/v1", "DaemonSet", "hostport-ds", namespace=NS) is not None:
        t.k8s.delete("apps/v1", "DaemonSet", "hostport-ds", namespace=NS)
    if c.chaos:
        # The boot_chaos play's mechanism, generic: same files (the tag names them), same once-only runner.
        node.at_boot(c.chaos.value, tag="homelab-boot-chaos")


def _version(script: str) -> int:
    """The number of a script version: "v14" -> 14."""
    found = re.fullmatch(r"v(\d+)", script)
    if found is None:
        raise ValueError(f"script version {script!r} is not vN")
    return int(found.group(1))


def _daemonset_ready(t: Test) -> bool:
    status = (t.k8s.get("apps/v1", "DaemonSet", "hostport-ds", namespace=NS) or Json()).obj("status")
    desired = status.int("desiredNumberScheduled", default=-1)
    return desired == status.int("numberReady", default=-2) == status.int("updatedNumberScheduled", default=-3)
