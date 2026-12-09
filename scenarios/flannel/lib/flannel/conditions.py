"""The conditions of a trial, and apply(). apply() sets the conditions on the lab node with the
experiment plays of the lab."""

import os
import re
import shlex
from dataclasses import dataclass
from enum import Enum

from ktest import JSON, Json, Node, Test

from .load import NS, hostport_daemonset, work_load

SUBNET_ENV = "/run/flannel/subnet.env"  # Flannel is ready when it writes this file


@dataclass(frozen=True)
class Lab:
    """The lab node and the lab paths, from `vars.flannel` in the site file."""

    node: Node
    script_dir: str  # private copies of the startup script (guard-vN), not in git
    lab_dir: str  # lab copies of some experiment plays
    experiments: str
    kubectl: str  # the kubectl that the localhost plays use
    api_host: str  # the API server address for Flannel and Multus, with api_endpoint_direct
    refresh_credentials: str  # refreshes the SSH certificate of the runner (24 h)

    @classmethod
    def from_site(cls, t: Test) -> "Lab":
        settings = t.settings(
            "flannel", {
                "node": "beelink",
                "script_dir": "/work/private",
                "lab_dir": "/work",
                "experiments": "/homelab/ansible-roles/experiments",
                "kubectl": "/tmp/k123-kubectl",
                "api_host": "10.1.1.28",
                "refresh_credentials": "python3 /homelab/ansible-roles/operators/runner_credentials.py",
            })
        return cls(node=t.node(settings.str("node")),
                   script_dir=settings.str("script_dir"),
                   lab_dir=settings.str("lab_dir"),
                   experiments=settings.str("experiments"),
                   kubectl=settings.str("kubectl"),
                   api_host=settings.str("api_host"),
                   refresh_credentials=settings.str("refresh_credentials"))

    def flannel_ready(self) -> bool:
        return bool(self.node.file(SUBNET_ENV))


@dataclass(frozen=True)
class BootCommand:
    at: int  # seconds since boot
    command: str


class Chaos(Enum):
    """One disruption in the new boot: a shell command, and the uptime (s) when it starts."""

    KILL_HOLD_SCRIPT = BootCommand(70, 'pkill -KILL -f "sbin/flannel-first\\$"')
    """Send SIGKILL to the hold script (flannel-first) 70 s after the boot starts."""

    RESTART_HOLD_SERVICE = BootCommand(70, 'systemctl restart flannel-first')
    """Restart the flannel-first service 70 s after the boot starts."""

    STOP_START_HOLD_SERVICE_LOOP = BootCommand(
        55,
        'for i in 1 2 3 4 5 6 7 8; do systemctl stop flannel-first; sleep 2; systemctl start flannel-first; sleep 2; '
        'systemctl kill -s KILL flannel-first; sleep 2; systemctl start flannel-first; sleep 2; done')
    """From 55 s: stop, start, kill and start the flannel-first service 8 times."""

    RESTART_KUBELET_WHILE_SETTLING = BootCommand(
        20, 'until [ -s /run/flannel/subnet.env ]; do sleep 0.2; done; sleep 3; systemctl restart kubelet')
    """Restart kubelet 3 s after Flannel is ready."""

    RESTART_CONTAINERD_WHILE_SETTLING = BootCommand(
        20, 'until [ -s /run/flannel/subnet.env ]; do sleep 0.2; done; sleep 3; systemctl restart containerd')
    """Restart containerd 3 s after Flannel is ready."""

    REMOVE_HELD_KUBE_PROXY_CONTAINER = BootCommand(
        70, 'timeout 120 crictl rm -f $(crictl ps -q --name "^kube-proxy\\$"); '
        'logger -t homelab-boot-chaos "crictl rm of the frozen kube-proxy: rc=$?"')
    """Remove the frozen kube-proxy container (crictl rm -f) 70 s after the boot starts."""

    REMOVE_KUBE_PROXY_CONTAINER_WHILE_SETTLING = BootCommand(
        20, 'until [ -s /run/flannel/subnet.env ]; do sleep 0.2; done; sleep 4; '
        'timeout 120 crictl rm -f $(crictl ps -q --name "^kube-proxy\\$"); '
        'logger -t homelab-boot-chaos "crictl rm of kube-proxy: rc=$?"')
    """Remove the kube-proxy container (crictl rm -f) 4 s after Flannel is ready."""

    KILL_FLANNELD_BEFORE_READY = BootCommand(
        20,
        'n=0; until [ -s /run/flannel/subnet.env ] || [ $n -ge 3 ]; do pkill -KILL -x flanneld && n=$((n+1)); sleep 2; '
        'done; logger -t homelab-boot-chaos "killed flanneld $n times"')
    """Send SIGKILL to flanneld, a maximum of 3 times, before it is ready."""

    DELETE_HOLD_SCRIPT_THEN_KILL = BootCommand(
        70, 'cp -a /usr/local/sbin/flannel-first /root/flannel-first.keep; rm -f /usr/local/sbin/flannel-first; '
        'systemctl kill -s KILL flannel-first; sleep 700; mv /root/flannel-first.keep /usr/local/sbin/flannel-first')
    """Delete the hold script from the disk, and send SIGKILL to the service. Put the script back
    after 700 s."""

    CLOCK_JUMP = BootCommand(
        60, 'L=/var/log/homelab-boot-chaos.log; '
        't() { systemctl show -p NextElapseUSecMonotonic --value $(systemctl list-units --all --no-legend '
        '"flannel-startup-hold-release-*.timer" | awk "{print \\$1}") | tr "\\n" " "; '
        '}; echo "== clockjump uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%T) timers due: $(t)" >> $L; '
        'date -s "+45 minutes" > /dev/null; sleep 30; '
        'echo "forward: uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%T) timers due: $(t)" >> $L; '
        'date -s "-90 minutes" > /dev/null; sleep 30; '
        'echo "backward: uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%T) timers due: $(t)" >> $L; '
        'systemctl restart systemd-timesyncd; sleep 20; '
        'echo "resynced: uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%T) synced=$(timedatectl show -p '
        'NTPSynchronized --value)" >> $L')
    """Move the wall clock +45 min, then -90 min. Then let NTP set the clock again."""

    CLOCK_JUMP_WITHOUT_NTP = BootCommand(
        60, 'L=/var/log/homelab-boot-chaos.log; '
        't() { systemctl show -p NextElapseUSecMonotonic --value $(systemctl list-units --all --no-legend '
        '"flannel-startup-hold-release-*.timer" | awk "{print \\$1}") | tr "\\n" " "; '
        '}; systemctl stop systemd-timesyncd; '
        'echo "== clockhold uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%F_%T) timers due: $(t)" >> $L; '
        'date -s "+45 minutes" >> $L 2>&1; sleep 30; '
        'echo "forward: uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%F_%T) timers due: $(t)" >> $L; '
        'date -s "-90 minutes" >> $L 2>&1; sleep 30; '
        'echo "backward: uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%F_%T) timers due: $(t)" >> $L; '
        'systemctl start systemd-timesyncd; sleep 20; '
        'echo "resynced: uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%F_%T) synced=$(timedatectl show -p '
        'NTPSynchronized --value)" >> $L')
    """The same clock jumps, with timesyncd stopped."""

    OVERWRITE_GATED_PORTMAP = BootCommand(
        30, 'L=/var/log/homelab-boot-chaos.log; s=/opt/cni/bin/portmap; src=/run/flannel-startup-hold/portmap.real; '
        '[ -s $src ] || { echo "== pmwrite: no gate copy, nothing done" >> $L; exit 0; }; cp $src /root/portmap.keep; '
        'want=$(sha256sum < /root/portmap.keep); cp -f /root/portmap.keep $s 2>> $L; a=$?; '
        'cp /root/portmap.keep $s.new 2>> $L; mv -f $s.new $s 2>> $L; b=$?; rm -f $s.new; '
        'install -m 0755 /root/portmap.keep $s 2>> $L; c=$?; '
        'echo "== pmwrite uptime $(cut -d. -f1 /proc/uptime): gated=$(mountpoint -q $s && echo yes || echo no) '
        'overwrite rc=$a rename rc=$b install rc=$c" >> $L; '
        'until [ -s /run/flannel/subnet.env ]; do sleep 1; done; sleep 90; '
        'echo "after the hold: uptime $(cut -d. -f1 /proc/uptime) gated=$(mountpoint -q $s && echo yes || echo no) '
        'plugin unchanged=$([ "$(sha256sum < $s)" = "$want" ] && echo yes || echo NO) files=$(ls /opt/cni/bin | wc '
        '-l)" >> $L; '
        'rm -f /root/portmap.keep')
    """Try to replace the gated portmap plugin (overwrite, rename, install) 30 s after the boot
    starts."""

    KILL_FLANNELD_AFTER_READY = BootCommand(
        20, 'until [ -s /run/flannel/subnet.env ]; do sleep 0.2; done; sleep 3; pkill -KILL -x flanneld')
    """Send SIGKILL to flanneld 3 s after it is ready."""


@dataclass(frozen=True)
class Conditions:
    """The node and cluster conditions of one trial. All options are off by default."""

    api_endpoint_direct: bool = False
    """Flannel and Multus connect directly to the API server (KUBERNETES_SERVICE_HOST/PORT), not
    through the ClusterIP."""
    endpoint_churn_every: int | None = None
    """A task restarts one backend Deployment (rolling) each N s during the trial."""
    hostport_pods: int | None = None
    """N of the 80 work pods on the node have 4 hostPorts each (None: do not change the load)."""
    lock_contention_loops: int = 0
    """N loops use the xtables lock from the start of the boot."""
    lock_contention_decays: bool = False
    """The contention decreases as the pods of the node start (target: 87 ready sandboxes)."""
    cpu_hog_loops: int = 0
    """N CPU busy loops from the start of the boot, for 10 min (CPU starvation)."""
    hostport_daemonset: bool = False
    """A DaemonSet pod with 4 hostPorts on the pod network runs on the node. A drain does not evict
    it."""
    flannel_delay: int = 0
    """Flannel stays off the node until N s after the API reports the new boot."""
    delete_kube_proxy_while_held: bool = False
    """A task deletes the kube-proxy pod of the node 3 s after it starts in the new boot."""
    delete_pods_before_flannel: bool = False
    """A task deletes four work pods (work-10..13) 45 s after the API reports the new boot. At that
    time, the pods still wait for Flannel."""
    chaos: Chaos | None = None
    """One disruption in the new boot."""


SETTLE_MAX = 120  # the time to wait for a settled and programmed node; then the reboot occurs
TRIAL_MAX = 780  # the time to watch the node after the reboot

# The decaying lock contention stops when the node has this number of ready sandboxes (80 work pods
# and the system pods).
SETTLED_SANDBOXES = 87
# RuntimeMaxSec of the unit of the startup script: before kubelet (v11 and later) or after kubelet
# (older versions).
BEFORE_KUBELET_RUNTIME_MAX = 720
AFTER_KUBELET_RUNTIME_MAX = 3700

FLANNEL_IMAGES = ["ghcr.io/flannel-io/flannel-cni-plugin:v1.9.1-flannel3", "ghcr.io/flannel-io/flannel:v0.28.9"]

# Experiments of earlier investigations: always off.
ALWAYS_OFF = [
    "{exp}/boot_delay/play.yml", "{work}/cni_conf_remove/play.yml", "{work}/uncordon_after_flannel/play.yml",
    "{work}/exec_trace/play.yml"
]


def toggle(t: Test,
           play: str,
           node: Node | None,
           on: bool,
           vars: JSON | None = None,
           env: dict[str, str] | None = None) -> None:
    """Run an experiment play: mode=install with its vars, or mode=uninstall. Use node=None for the
    localhost plays. There is no undo, because each trial sets all experiments."""
    if on:
        t.ansible.play(play, limit=node, vars={"mode": "install", **(vars or {})}, env=env)
    else:
        t.ansible.play(play, limit=node, vars={"mode": "uninstall"}, env=env)


def apply(t: Test, lab: Lab, conditions: Conditions, script: str) -> None:
    """Set each experiment on the node on or off. Other node state stays as the last trial left it."""
    exp, work, node = lab.experiments, lab.lab_dir, lab.node
    kubectl = {"KUBECTL": lab.kubectl}
    # The node can still reboot after the previous trial.
    t.wait.until(node.reachable, timeout=600, interval=5, what=f"{node.name} answers over SSH")
    if lab.refresh_credentials:
        t.shell(lab.refresh_credentials, timeout=120)
    for play in ALWAYS_OFF:
        toggle(t, play.format(exp=exp, work=work), node, False)
    toggle(t, f"{work}/multus_readiness/play.yml", None, False, env=kubectl)
    toggle(
        t, f"{exp}/lock_contention/play.yml", node, conditions.lock_contention_loops > 0, {
            "lock_contention_loops": conditions.lock_contention_loops,
            "lock_contention_decay_target": SETTLED_SANDBOXES if conditions.lock_contention_decays else 0
        })
    # containerd_wipe is the production boot flow of the lab. It is always on, and it gets the Flannel
    # images and the pause image before the boot.
    toggle(t, f"{exp}/containerd_wipe/play.yml", node, True, {
        "containerd_wipe_prefetch": True,
        "containerd_wipe_prefetch_images": [*FLANNEL_IMAGES, "registry.k8s.io/pause:3.6"]
    })
    toggle(t,
           f"{exp}/api_endpoint_env/play.yml",
           None,
           conditions.api_endpoint_direct, {
               "api_endpoint_host": lab.api_host,
               "api_endpoint_port": 6443
           },
           env=kubectl)
    # Pod IP reservations that leak from the previous boot can use all addresses. Release them.
    t.ansible.play(f"{exp}/ipam_gc/play.yml", limit=node, vars={"mode": "run"})
    _startup_script(t, lab, script)
    toggle(t, f"{work}/multus_atomic_install/play.yml", None, True, env=kubectl)
    if conditions.hostport_pods is not None:
        # This changes the long-lived load of the lab, so there is no undo.
        t.k8s.apply(work_load(node.name, 80, conditions.hostport_pods), undo=False)
    toggle(t, f"{work}/cpu_hog/play.yml", node, conditions.cpu_hog_loops > 0,
           {"cpu_hog_loops": conditions.cpu_hog_loops})
    if conditions.hostport_daemonset:
        t.k8s.apply(hostport_daemonset(node.name), undo=False)
        # Not necessary: with the contention of the previous trial, the rollout can take longer.
        t.wait.until(lambda: _daemonset_ready(t),
                     timeout=300,
                     interval=5,
                     what="the hostport-ds rollout is complete",
                     on_timeout="return")
    elif t.k8s.get("apps/v1", "DaemonSet", "hostport-ds", namespace=NS) is not None:
        t.k8s.delete("apps/v1", "DaemonSet", "hostport-ds", namespace=NS)
    if conditions.chaos:
        at_next_boot(node, conditions.chaos.value)


def _startup_script(t: Test, lab: Lab, script: str) -> None:
    """Set the startup script. "none" turns it off. Otherwise guard-vN runs as the before-kubelet
    unit (v11 and later) or as the older after-kubelet unit. The after-kubelet play also removes the
    script."""
    after_kubelet = f"{lab.experiments}/flannel_first/play.yml"
    if script == "none":
        toggle(t, after_kubelet, lab.node, False)
        return
    path = os.path.join(lab.script_dir, f"guard-{script}")
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    found = re.fullmatch(r"v(\d+)", script)
    if found is None:
        raise ValueError(f"script version {script!r} is not vN")
    if int(found.group(1)) >= 11:
        toggle(t, f"{lab.lab_dir}/flannel_first_v11/play.yml", lab.node, True, {
            "flannel_first_script": path,
            "flannel_first_runtime_max_seconds": BEFORE_KUBELET_RUNTIME_MAX
        })
    else:
        toggle(
            t, after_kubelet, lab.node, True, {
                "flannel_first_script": path,
                "flannel_first_needs_jq": True,
                "flannel_first_runtime_max_seconds": AFTER_KUBELET_RUNTIME_MAX
            })


def _daemonset_ready(t: Test) -> bool:
    status = (t.k8s.get("apps/v1", "DaemonSet", "hostport-ds", namespace=NS) or Json()).obj("status")
    desired = status.int("desiredNumberScheduled", default=-1)
    return desired == status.int("numberReady", default=-2) == status.int("updatedNumberScheduled", default=-3)


TAG = "homelab-boot-chaos"
RUNNER = f"""#!/bin/sh
# Run the command in /var/lib/{TAG}.armed (line 1: uptime, rest: command) once, at that uptime.
f=/var/lib/{TAG}.armed
[ -e "$f" ] || exit 0
at=$(sed -n 1p "$f"); cmd=$(sed -n '2,$p' "$f")
while [ "$(cut -d. -f1 /proc/uptime)" -lt "$at" ]; do sleep 0.5; done
rm -f "$f"; sync
logger -t {TAG} "uptime ${{at}}s: $cmd"
sh -c "$cmd"
"""
UNIT = f"""[Unit]
Description=run one command at a set uptime of the next boot, once
DefaultDependencies=no
After=local-fs.target
[Service]
Type=simple
ExecStart=/usr/local/sbin/{TAG}
[Install]
WantedBy=multi-user.target
"""


def at_next_boot(node: Node, boot_command: BootCommand) -> None:
    """Run the command one time in the next boot of the node, at its uptime. The runner removes the
    armed file (and syncs) before the command runs. Thus a command that crashes the node cannot run
    again. The undo removes the runner."""
    node.run(
        f"cat > /usr/local/sbin/{TAG} <<'EOF_RUNNER'\n{RUNNER}EOF_RUNNER\nchmod 0755 /usr/local/sbin/{TAG}\n"
        f"cat > /etc/systemd/system/{TAG}.service <<'EOF_UNIT'\n{UNIT}EOF_UNIT\n"
        f"printf '%s\\n%s\\n' {boot_command.at} {shlex.quote(boot_command.command)} > /var/lib/{TAG}.armed\n"
        f"systemctl daemon-reload && systemctl enable --quiet {TAG}.service",
        undo=f"systemctl disable --quiet {TAG}.service 2>/dev/null; rm -f /etc/systemd/system/{TAG}.service "
        f"/usr/local/sbin/{TAG} /var/lib/{TAG}.armed; systemctl daemon-reload")
