"""The conditions of a trial and apply(), which sets them on the lab node with the lab's experiment plays."""

import os
import re
import shlex
from dataclasses import dataclass
from enum import Enum

from ktest import JSON, Json, Node, Test

from .load import NS, hostport_daemonset, work_load

SUBNET_ENV = "/run/flannel/subnet.env"  # Flannel is ready once it wrote this


@dataclass(frozen=True)
class Lab:
    """The lab node and paths, from the site file's `vars.flannel`."""

    node: Node
    script_dir: str  # private copies of the startup script (guard-vN), never in git
    lab_dir: str  # lab copies of some experiment plays
    experiments: str
    kubectl: str  # the kubectl the localhost plays use
    api_host: str  # the API server address Flannel and Multus use with api_endpoint_direct
    refresh_credentials: str  # refreshes the runner's SSH certificate (24 h)

    @classmethod
    def from_site(cls, t: Test) -> "Lab":
        s = t.settings(
            "flannel", {
                "node": "beelink",
                "script_dir": "/work/private",
                "lab_dir": "/work",
                "experiments": "/homelab/ansible-roles/experiments",
                "kubectl": "/tmp/k123-kubectl",
                "api_host": "10.1.1.28",
                "refresh_credentials": "python3 /homelab/ansible-roles/operators/runner_credentials.py",
            })
        return cls(t.node(s.str("node")), s.str("script_dir"), s.str("lab_dir"), s.str("experiments"), s.str("kubectl"),
                   s.str("api_host"), s.str("refresh_credentials"))

    def flannel_ready(self) -> bool:
        return bool(self.node.file(SUBNET_ENV))


@dataclass(frozen=True)
class BootCommand:
    at: int  # seconds since boot
    command: str


class Chaos(Enum):
    """One disruption in the new boot: a shell command and the uptime (s) it starts at."""

    KILL_HOLD_SCRIPT = BootCommand(70, 'pkill -KILL -f "sbin/flannel-first\\$"')
    """SIGKILL the hold script (flannel-first) 70 s into the boot."""

    RESTART_HOLD_SERVICE = BootCommand(70, 'systemctl restart flannel-first')
    """restart the flannel-first service 70 s into the boot."""

    STOP_START_HOLD_SERVICE_LOOP = BootCommand(
        55,
        'for i in 1 2 3 4 5 6 7 8; do systemctl stop flannel-first; sleep 2; systemctl start flannel-first; sleep 2; '
        'systemctl kill -s KILL flannel-first; sleep 2; systemctl start flannel-first; sleep 2; done')
    """from 55 s: stop/start/kill/start the flannel-first service 8 times."""

    RESTART_KUBELET_WHILE_SETTLING = BootCommand(
        20, 'until [ -s /run/flannel/subnet.env ]; do sleep 0.2; done; sleep 3; systemctl restart kubelet')
    """restart kubelet 3 s after Flannel is ready."""

    RESTART_CONTAINERD_WHILE_SETTLING = BootCommand(
        20, 'until [ -s /run/flannel/subnet.env ]; do sleep 0.2; done; sleep 3; systemctl restart containerd')
    """restart containerd 3 s after Flannel is ready."""

    REMOVE_HELD_KUBE_PROXY_CONTAINER = BootCommand(
        70, 'timeout 120 crictl rm -f $(crictl ps -q --name "^kube-proxy\\$"); '
        'logger -t homelab-boot-chaos "crictl rm of the frozen kube-proxy: rc=$?"')
    """crictl rm -f the (frozen) kube-proxy container 70 s into the boot."""

    REMOVE_KUBE_PROXY_CONTAINER_WHILE_SETTLING = BootCommand(
        20, 'until [ -s /run/flannel/subnet.env ]; do sleep 0.2; done; sleep 4; '
        'timeout 120 crictl rm -f $(crictl ps -q --name "^kube-proxy\\$"); '
        'logger -t homelab-boot-chaos "crictl rm of kube-proxy: rc=$?"')
    """crictl rm -f the kube-proxy container 4 s after Flannel is ready."""

    KILL_FLANNELD_BEFORE_READY = BootCommand(
        20,
        'n=0; until [ -s /run/flannel/subnet.env ] || [ $n -ge 3 ]; do pkill -KILL -x flanneld && n=$((n+1)); sleep 2; '
        'done; logger -t homelab-boot-chaos "killed flanneld $n times"')
    """SIGKILL flanneld up to 3 times before it is ready."""

    DELETE_HOLD_SCRIPT_THEN_KILL = BootCommand(
        70, 'cp -a /usr/local/sbin/flannel-first /root/flannel-first.keep; rm -f /usr/local/sbin/flannel-first; '
        'systemctl kill -s KILL flannel-first; sleep 700; mv /root/flannel-first.keep /usr/local/sbin/flannel-first')
    """delete the hold script from disk and SIGKILL the service (put back after 700 s)."""

    CLOCK_JUMP = BootCommand(
        60, 'L=/var/log/homelab-boot-chaos.log; '
        't() { systemctl show -p NextElapseUSecMonotonic --value $(systemctl list-units --all --no-legend '
        '"flannel-startup-hold-release-*.timer" | awk "{print \\$1}") | tr "\\n" " "; '
        ''
        '}; echo "== clockjump uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%T) timers due: $(t)" >> $L; '
        'date -s "+45 minutes" > /dev/null; sleep 30; '
        'echo "forward: uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%T) timers due: $(t)" >> $L; '
        'date -s "-90 minutes" > /dev/null; sleep 30; '
        'echo "backward: uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%T) timers due: $(t)" >> $L; '
        'systemctl restart systemd-timesyncd; sleep 20; '
        'echo "resynced: uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%T) synced=$(timedatectl show -p '
        'NTPSynchronized --value)" >> $L')
    """move the wall clock +45 min then -90 min, then let NTP resync."""

    CLOCK_JUMP_WITHOUT_NTP = BootCommand(
        60, 'L=/var/log/homelab-boot-chaos.log; '
        't() { systemctl show -p NextElapseUSecMonotonic --value $(systemctl list-units --all --no-legend '
        '"flannel-startup-hold-release-*.timer" | awk "{print \\$1}") | tr "\\n" " "; '
        ''
        '}; systemctl stop systemd-timesyncd; '
        'echo "== clockhold uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%F_%T) timers due: $(t)" >> $L; '
        'date -s "+45 minutes" >> $L 2>&1; sleep 30; '
        'echo "forward: uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%F_%T) timers due: $(t)" >> $L; '
        'date -s "-90 minutes" >> $L 2>&1; sleep 30; '
        'echo "backward: uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%F_%T) timers due: $(t)" >> $L; '
        'systemctl start systemd-timesyncd; sleep 20; '
        'echo "resynced: uptime $(cut -d. -f1 /proc/uptime) wall $(date -u +%F_%T) synced=$(timedatectl show -p '
        'NTPSynchronized --value)" >> $L')
    """the same clock jumps with timesyncd stopped."""

    OVERWRITE_GATED_PORTMAP = BootCommand(
        30, 'L=/var/log/homelab-boot-chaos.log; s=/opt/cni/bin/portmap; src=/run/flannel-startup-hold/portmap.real; '
        '[ -s $src ] || { echo "== pmwrite: no gate copy, nothing done" >> $L; exit 0; }; cp $src /root/portmap.keep; '
        'want=$(sha256sum < /root/portmap.keep); cp -f /root/portmap.keep $s 2>> $L; a=$?; '
        'cp /root/portmap.keep $s.new 2>> $L; mv -f $s.new $s 2>> $L; b=$?; rm -f $s.new; '
        'install -m 0755 /root/portmap.keep $s 2>> $L; c=$?; '
        'echo "== pmwrite uptime $(cut -d. -f1 /proc/uptime): gated=$(mountpoint -q $s && echo yes || echo no) '
        'overwrite rc=$a rename rc=$b install rc=$c" >> $L; '
        ''
        'until [ -s /run/flannel/subnet.env ]; do sleep 1; done; sleep 90; '
        'echo "after the hold: uptime $(cut -d. -f1 /proc/uptime) gated=$(mountpoint -q $s && echo yes || echo no) '
        'plugin unchanged=$([ "$(sha256sum < $s)" = "$want" ] && echo yes || echo NO) files=$(ls /opt/cni/bin | wc '
        '-l)" >> $L; '
        ''
        'rm -f /root/portmap.keep')
    """try to overwrite/rename/install over the gated portmap plugin 30 s into the boot."""

    KILL_FLANNELD_AFTER_READY = BootCommand(
        20, 'until [ -s /run/flannel/subnet.env ]; do sleep 0.2; done; sleep 3; pkill -KILL -x flanneld')
    """SIGKILL flanneld 3 s after it is ready."""


@dataclass(frozen=True)
class Conditions:
    """The node and cluster conditions of one trial. Every option is off by default."""

    api_endpoint_direct: bool = False
    """Flannel and Multus reach the API server directly (KUBERNETES_SERVICE_HOST/PORT), not via the ClusterIP."""
    endpoint_churn_every: int | None = None
    """One backend Deployment is rolling-restarted every N s for the whole trial."""
    hostport_pods: int | None = None
    """N of the 80 work pods on the node have 4 hostPorts each (None: leave the load as it is)."""
    lock_contention_loops: int = 0
    """N synthetic loops contending for the xtables lock from boot."""
    lock_contention_decays: bool = False
    """The contention decays as the node's pods come up (target 87 ready sandboxes)."""
    cpu_hog_loops: int = 0
    """N CPU busy loops from boot, for 10 min (CPU starvation)."""
    hostport_daemonset: bool = False
    """A DaemonSet pod with 4 hostPorts on the pod network runs on the node (a drain does not evict it)."""
    flannel_delay: int = 0
    """Flannel is kept off the node until N s after the API reports the new boot."""
    delete_kube_proxy_while_held: bool = False
    """The node's kube-proxy pod is deleted 3 s after it starts in the new boot."""
    delete_pods_before_flannel: bool = False
    """Four work pods (work-10..13) are deleted 45 s after the new boot is reported (pods still waiting for Flannel)."""
    chaos: Chaos | None = None
    """One disruption in the new boot."""


SETTLE_MAX = 120  # wait this long for a settled, programmed node, then reboot anyway
TRIAL_MAX = 780  # watch the node this long after the reboot

# Decaying lock contention fades out as the node's ready sandboxes approach this (80 work pods + system pods).
SETTLED_SANDBOXES = 87
# RuntimeMaxSec of the startup script's unit: before kubelet (v11 and later) or after kubelet (older).
BEFORE_KUBELET_RUNTIME_MAX = 720
AFTER_KUBELET_RUNTIME_MAX = 3700

FLANNEL_IMAGES = ["ghcr.io/flannel-io/flannel-cni-plugin:v1.9.1-flannel3", "ghcr.io/flannel-io/flannel:v0.28.9"]

# Experiments of earlier investigations: always switched off.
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
    """An experiment play: mode=install with its vars, or mode=uninstall. node=None for localhost plays.
    No undo: every trial sets every experiment."""
    if on:
        t.ansible.play(play, limit=node, vars={"mode": "install", **(vars or {})}, env=env)
    else:
        t.ansible.play(play, limit=node, vars={"mode": "uninstall"}, env=env)


def apply(t: Test, lab: Lab, c: Conditions, script: str) -> None:
    """Set every experiment on the node on or off. The node stays as the last trial left it."""
    exp, work, node = lab.experiments, lab.lab_dir, lab.node
    kubectl = {"KUBECTL": lab.kubectl}
    # The previous trial may have left the node rebooting.
    t.wait.until(node.reachable, timeout=600, interval=5, what=f"{node.name} answers over SSH")
    if lab.refresh_credentials:
        t.shell(lab.refresh_credentials, timeout=120)
    for play in ALWAYS_OFF:
        toggle(t, play.format(exp=exp, work=work), node, False)
    toggle(t, f"{work}/multus_readiness/play.yml", None, False, env=kubectl)
    toggle(
        t, f"{exp}/lock_contention/play.yml", node, c.lock_contention_loops > 0, {
            "lock_contention_loops": c.lock_contention_loops,
            "lock_contention_decay_target": SETTLED_SANDBOXES if c.lock_contention_decays else 0
        })
    # containerd_wipe is the lab's prod boot flow: always on, prefetching Flannel's and the pause image.
    toggle(t, f"{exp}/containerd_wipe/play.yml", node, True, {
        "containerd_wipe_prefetch": True,
        "containerd_wipe_prefetch_images": [*FLANNEL_IMAGES, "registry.k8s.io/pause:3.6"]
    })
    toggle(t,
           f"{exp}/api_endpoint_env/play.yml",
           None,
           c.api_endpoint_direct, {
               "api_endpoint_host": lab.api_host,
               "api_endpoint_port": 6443
           },
           env=kubectl)
    # Leaked pod-IP reservations from the previous boot would starve this trial; release them.
    t.ansible.play(f"{exp}/ipam_gc/play.yml", limit=node, vars={"mode": "run"})
    _startup_script(t, lab, script)
    toggle(t, f"{work}/multus_atomic_install/play.yml", None, True, env=kubectl)
    if c.hostport_pods is not None:
        # Changes the lab's long-lived load: no undo.
        t.k8s.apply(work_load(node.name, 80, c.hostport_pods), undo=False)
    toggle(t, f"{work}/cpu_hog/play.yml", node, c.cpu_hog_loops > 0, {"cpu_hog_loops": c.cpu_hog_loops})
    if c.hostport_daemonset:
        t.k8s.apply(hostport_daemonset(node.name), undo=False)
        # Not required: under the previous trial's contention it may still be rolling out.
        t.wait.until(lambda: _daemonset_ready(t),
                     timeout=300,
                     interval=5,
                     what="hostport-ds rolled out",
                     on_timeout="return")
    elif t.k8s.get("apps/v1", "DaemonSet", "hostport-ds", namespace=NS) is not None:
        t.k8s.delete("apps/v1", "DaemonSet", "hostport-ds", namespace=NS)
    if c.chaos:
        at_next_boot(node, c.chaos.value)


def _startup_script(t: Test, lab: Lab, script: str) -> None:
    """Off for "none"; otherwise guard-vN as the before-kubelet unit (v11 and later) or the older after-kubelet
    one. The after-kubelet play also removes the script."""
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


def at_next_boot(node: Node, c: BootCommand) -> None:
    """Run c.command once in the node's next boot, c.at s after boot. The armed file is removed (and synced)
    before the command runs, so a command that crashes the node cannot repeat. Undone at cleanup."""
    node.run(
        f"cat > /usr/local/sbin/{TAG} <<'EOF_RUNNER'\n{RUNNER}EOF_RUNNER\nchmod 0755 /usr/local/sbin/{TAG}\n"
        f"cat > /etc/systemd/system/{TAG}.service <<'EOF_UNIT'\n{UNIT}EOF_UNIT\n"
        f"printf '%s\\n%s\\n' {c.at} {shlex.quote(c.command)} > /var/lib/{TAG}.armed\n"
        f"systemctl daemon-reload && systemctl enable --quiet {TAG}.service",
        undo=f"systemctl disable --quiet {TAG}.service 2>/dev/null; rm -f /etc/systemd/system/{TAG}.service "
        f"/usr/local/sbin/{TAG} /var/lib/{TAG}.armed; systemctl daemon-reload")
