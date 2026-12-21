"""Shared code for the portmap tests: portmap/ installs a portmap release on the node, and
portmap_installed/ tests the portmap that is installed on the node (install=False).

The problem:
In portmap v0.8.6, the DEL command has no `len(PortMaps) == 0` guard. Version v0.8.7 adds this
guard (containernetworking/plugins#509). On v0.8.6, the DEL of each pod runs approximately 16
iptables commands. This also occurs for a pod that has no hostPorts.

With iptables-legacy, each command writes the full NAT table again. The command holds the xtables
lock while it writes. With 25,000 Services, the NAT table has approximately 125,000 lines, and one
command takes 70-100 ms. When many pods stop at the same time, their portmap processes wait in a
queue for the lock.

Lab results on v0.8.6 (one worker, 4 CPUs):
  - 30 pods: 33 portmap processes at the same time. The longest call takes 42 s.
  - 80 pods: 83 portmap processes at the same time. Calls take up to 99 s. Pods stay Terminating
    for up to 160 s.
  - 106 pods: kubelet stops CNI calls at its 120 s limit and logs DeadlineExceeded. The portmap
    processes continue without a parent (ppid 1).
On v0.8.7, the same pods cause no iptables commands from portmap. The longest call takes 3 s.

The Debian package kubernetes-cni 0.8.7-00 contains the v0.8.6 plugins. For this reason, the tests
use the upstream release archives. They also examine the sha256 of portmap.

The setup:
  1. Install the portmap version on the first node of the `workers` group. The cleanup runs at the
     start and at the end of each test: it restores portmap, sets the CNI label again and deletes
     the namespace ktest-portmap.
  2. Add Services until the cluster has SERVICES Services (25,000). Each Service has one
     endpoint: a pause pod on a node that is not the target node.
  3. Start the work pods on the target node. These are pause pods without hostPorts.
  4. Wait until kube-proxy has written the rules.
Then the delete test stops the pods, or the reboot test reboots the node. The samplers run while
the action runs and until portmap is quiet. Then the test looks for a pile-up of portmap and
iptables processes.

The reboot test:
After a reboot, the pile-up comes from DEL commands. When the CNI is not ready, the sandbox ADD of a
pod fails, and kubelet runs a DEL for the failed sandbox. If the CNI is ready before the pods start,
no DEL runs, and v0.8.6 passes. For this reason, the reboot test holds the CNI: it removes the
label `cni_hold_label` before the reboot, and sets it again CNI_HOLD seconds after the new boot.
Without the label, the result depends on whether the CNI is late by chance.

Results on the lab node, 2026-12-09 (beelink: cgroup v1, iptables-legacy, 124,852 NAT lines, 99 pods):
  v0.8.6 delete  FAIL: 99 portmap processes at the same time. The median portmap DEL takes 112 s.
                 102 processes wait for the lock. kubelet logs DeadlineExceeded. All pods are gone
                 after 179 s.
  v0.8.7 delete  PASS: all pods are gone after 78 s.
  v0.8.6 reboot  FAIL (CNI held for 120 s): 101 portmap and 89 iptables processes at the same time.
                 All pods run again 3 min after Flannel starts.
  v0.8.7 reboot  PASS (CNI held for 120 s): all pods run again 54 s after Flannel starts.
Without the hold, the v0.8.6 reboot test failed one time (Flannel was late by chance) and passed
one time. The reboot tests ran without the startup hold script (flannel-first), as in production.
"""

import datetime
import hashlib
import io
import json
import pathlib
import shlex
import statistics
import tarfile
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ktest_api import Node

from ktest import CniExecSummary, LockSummary, ProcsSummary, Test, param

CNI_BIN_DIR = "/opt/cni/bin"
CNI_CONF_DIR = "/etc/cni/net.d"
NAMESPACE = "ktest-portmap"  # the Services and the pods of the tests
PAUSE = "registry.k8s.io/pause:3.10"

# The load.
SERVICES = 25000  # the number of Services in the cluster after the setup
BACKENDS = 8  # the number of endpoint pods for the Services (on the other nodes)
PODS = 100  # the number of work pods on the target node (fewer if the node has no room)
MIN_PODS = 30  # the lab showed the pile-up with 30 pods

# The limits. On v0.8.6, the measured values are much higher. On v0.8.7, they are much lower.
MAX_PORTMAP_AT_ONCE = 10
MAX_PORTMAP_CALL = 30.0  # seconds
MAX_IPTABLES_AT_ONCE = 10
KUBELET_CNI_LIMIT = 120.0  # seconds. After this time, kubelet stops a CNI call.

SAMPLERS = ("xtables_lock", "cni_exec", "procs")
QUIET = 20.0  # seconds. The observation ends when no portmap process has run for this time,
QUIET_MAX = "15m"  # or at this time. Then the check "the portmap work ends" fails.
CNI_HOLD = 120  # seconds after the new boot until the reboot test lets the CNI start

REBOOT_PARAMS = {
    "reboot_command": param(
        str,
        default="",
        doc="a command on this machine that reboots the node (it gets KTEST_NODE and KTEST_BOOT_ID); empty: SSH",
    ),
    "cni_hold_label": param(
        str, default="", doc="the node label key=value that the CNI DaemonSet needs; empty: no hold"
    ),
}


@dataclass(frozen=True)
class Version:
    tag: str
    archive_sha256: str
    portmap_sha256: str
    cni_versions: tuple[str, ...] = ("0.1.0", "0.2.0", "0.3.0", "0.3.1", "0.4.0")  # from CNI_COMMAND=VERSION

    @property
    def url(self) -> str:
        return (
            f"https://github.com/containernetworking/plugins/releases/download/{self.tag}/"
            f"cni-plugins-linux-amd64-{self.tag}.tgz"
        )


V086 = Version(
    "v0.8.6",
    "994fbfcdbb2eedcfa87e48d8edb9bb365f4e2747a7e47658482556c12fd9b2f5",
    "3ed19248914b652331c5356ffc048465afd38d8b37f80a11ff1433a8076192e1",
)
V087 = Version(
    "v0.8.7",
    "977824932d5667c7a37aa6a3cbba40100a6873e7bd97e83e8be837e3e7afd0a8",
    "b9ef08b24776baf5db13cf3ea488b79180290510bb255e24c6280dba421dd67b",
)


# The two tests.


def delete_test(t: Test, version: Version, install: bool = True) -> None:
    """Stop all work pods at the same time (scale to 0). Look for the pile-up while the pods stop.
    With install=False, the test uses the installed portmap, and it must be `version`."""
    workers = t.nodes.group("workers")
    if not workers:
        raise RuntimeError('the inventory has no node in the group "workers"')
    node = workers[0]
    with t.step("clean up leftovers", node=node):
        clean(t, node)
    try:
        pods = prepare(t, node, version, install)
        watch(t, node, lambda: stop_pods(t, node, pods))
    finally:
        with t.step("cleanup", node=node):
            clean(t, node)


def reboot_test(t: Test, version: Version, reboot_command: str, cni_hold_label: str, install: bool = True) -> None:
    """Reboot the node that has the work pods. Look for the pile-up while the pods start again. The
    samplers record from early in the boot, before containerd starts. With install=False, the test
    uses the installed portmap, and it must be `version`."""
    workers = t.nodes.group("workers")
    if not workers:
        raise RuntimeError('the inventory has no node in the group "workers"')
    node = workers[0]
    with t.step("clean up leftovers", node=node):
        clean(t, node, cni_hold_label)
    try:
        pods = prepare(t, node, version, install)
        watch(t, node, lambda: reboot(t, node, pods, reboot_command, cni_hold_label), whole_boot=True)
    finally:
        with t.step("cleanup", node=node):
            clean(t, node, cni_hold_label)


# The setup and the cleanup.


def clean(t: Test, node: Node, cni_hold_label: str = "") -> None:
    """Idempotent: set the known good state. Restore the original portmap, set the CNI label again,
    and delete the namespace with the Services and the pods. It needs no data from an earlier run."""
    node.restore_file(CNI_BIN_DIR + "/portmap", ignore_not_found=True)
    if cni_hold_label:
        key, _, value = cni_hold_label.partition("=")
        t.k8s.set_labels("v1", "Node", node.name, {key: value})
    t.k8s.delete("v1", "Namespace", NAMESPACE, wait="30m", ignore_not_found=True)


def prepare(t: Test, node: Node, version: Version, install: bool) -> int:
    """Install portmap (or check the installed portmap) and add the load. Return the number of work pods."""
    with t.step("preflight", node=node):
        preflight(t, node)
    if install:
        with t.step("install portmap " + version.tag, node=node):
            install_portmap(t, node, version)
    else:
        with t.step("check the installed portmap", node=node):
            check_installed(t, node, version)
    with t.step("add the Services", node=node):
        add_services(t, node)
    with t.step("start the work pods", node=node):
        pods = start_pods(t, node)
    with t.step("wait until kube-proxy programs the rules", node=node):
        wait_programmed(t, node)
    return pods


def preflight(t: Test, node: Node) -> None:
    """Make sure that the node is ready and that no CNI work is in progress. Otherwise, a slow
    result can have a cause other than portmap."""
    t.wait.node_ready(node, timeout="5m")
    t.wait.pods_settled(node, timeout="10m")
    t.wait.until(
        lambda: not node.processes(r"^(portmap|ip6?tables)$"),
        timeout="5m",
        interval=2,
        what="no portmap or iptables process runs on the node",
    )


def install_portmap(t: Test, node: Node, version: Version) -> None:
    """Install the portmap of the test version. clean() installs the original portmap again."""
    if node.facts().architecture != "x86_64":
        raise RuntimeError(f"{node.name} is not x86_64; the tests use the amd64 release")
    conf_dir = shlex.quote(CNI_CONF_DIR)
    first = node.run(
        f"ls {conf_dir}/*.conf {conf_dir}/*.conflist 2>/dev/null | sort | head -n 1", sudo=True
    ).stdout.strip()
    conf = node.file(first, sudo=True)
    wanted = json.loads(conf.text if conf else "{}").get("cniVersion", "")
    if wanted not in version.cni_versions:
        raise RuntimeError(
            f"{first} has cniVersion {wanted!r}; portmap {version.tag} supports {', '.join(version.cni_versions)}"
        )
    node.replace_file(CNI_BIN_DIR + "/portmap", portmap_binary(version), mode="0755")
    t.log(f"{node.name}: portmap {version.tag} is installed ({first}: cniVersion {wanted})")


def check_installed(t: Test, node: Node, version: Version) -> None:
    """Make sure that the installed portmap is `version`. Without CNI_COMMAND, portmap writes its
    version, for example "CNI portmap plugin v0.8.7"."""
    about = node.run(f"{CNI_BIN_DIR}/portmap 2>&1", check=False).stdout.strip()
    if version.tag not in about.split():
        raise RuntimeError(f"{node.name}: {CNI_BIN_DIR}/portmap is {about!r}, not {version.tag}")
    t.log(f"{node.name}: {about}")


def portmap_binary(version: Version) -> bytes:
    """Get portmap from the release archive. The archive stays in ~/.cache/ktest/cni-plugins."""
    cache = pathlib.Path.home() / ".cache" / "ktest" / "cni-plugins"
    archive = cache / version.url.rsplit("/", 1)[1]
    if not archive.exists():
        cache.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(version.url, timeout=300) as response:
            partial = archive.with_suffix(".part")
            partial.write_bytes(response.read())
        partial.rename(archive)
    data = archive.read_bytes()
    if hashlib.sha256(data).hexdigest() != version.archive_sha256:
        archive.unlink()
        raise RuntimeError(f"{version.url}: the sha256 is not {version.archive_sha256}")
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        member = tar.extractfile("./portmap")
        binary = member.read() if member else b""
    if hashlib.sha256(binary).hexdigest() != version.portmap_sha256:
        raise RuntimeError(f"{version.url}: the sha256 of portmap is not {version.portmap_sha256}")
    return binary


def add_services(t: Test, node: Node) -> None:
    """Add Services with one port until the cluster has SERVICES. Each Service selects one backend
    pod. As a result, kube-proxy writes the rules for one endpoint for each Service."""
    t.k8s.create_namespace(NAMESPACE)
    have = len(t.k8s.list("v1", "Service", all_namespaces=True))
    add = max(0, SERVICES - have)
    t.log(f"the cluster has {have} Services. The test adds {add}.")
    if not add:
        return
    # Pause pods on the other nodes, also on control-plane nodes. The Services select them by pod name.
    not_on: dict[str, Any] = {
        "matchExpressions": [{"key": "kubernetes.io/hostname", "operator": "NotIn", "values": [node.name]}]
    }
    affinity: dict[str, Any] = {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [not_on]}}
    spec: dict[str, Any] = {
        "affinity": {"nodeAffinity": affinity},
        "tolerations": [
            {"key": key, "operator": "Exists", "effect": "NoSchedule"}
            for key in ("node-role.kubernetes.io/master", "node-role.kubernetes.io/control-plane")
        ],
    }
    t.k8s.apply(pause_set("StatefulSet", "backend", BACKENDS, spec))
    t.wait.until(
        lambda: len(t.k8s.running_pods(NAMESPACE, label_selector="app=backend")) == BACKENDS,
        timeout="10m",
        what=f"{BACKENDS} backend pods run",
    )
    for first in t.progress(range(0, add, 1000), what=f"add {add} Services in batches of 1000"):
        t.k8s.apply([service(i) for i in range(first, min(first + 1000, add))])


def pause_set(kind: str, name: str, replicas: int, spec: dict[str, Any]) -> dict[str, Any]:
    """A Deployment or StatefulSet of pause pods with the label app=<name>."""
    pod: dict[str, Any] = {
        **spec,
        "terminationGracePeriodSeconds": 1,
        # Without this setting, the Services in the namespace add too many environment variables (E2BIG).
        "enableServiceLinks": False,
        "containers": [
            {
                "name": "pause",
                "image": PAUSE,
                "ports": [{"containerPort": 8080}],
                "resources": {"requests": {"cpu": "1m", "memory": "4Mi"}},
            }
        ],
    }
    body: dict[str, Any] = {
        "replicas": replicas,
        "selector": {"matchLabels": {"app": name}},
        "template": {"metadata": {"labels": {"app": name}}, "spec": pod},
    }
    if kind == "StatefulSet":
        body.update({"serviceName": name, "podManagementPolicy": "Parallel"})
    return {"apiVersion": "apps/v1", "kind": kind, "metadata": {"name": name, "namespace": NAMESPACE}, "spec": body}


def service(i: int) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": f"svc-{i}", "namespace": NAMESPACE},
        "spec": {
            "selector": {"statefulset.kubernetes.io/pod-name": f"backend-{i % BACKENDS}"},
            "ports": [{"port": 80, "targetPort": 8080}],
        },
    }


def allocatable_pods(t: Test, node: Node) -> str | None:
    """The allocatable pods of the node in the API, or None if the kubelet has not reported them yet."""
    status = t.k8s.node(node)
    return status.allocatable.get("pods") if status is not None else None


def start_pods(t: Test, node: Node) -> int:
    """Start the work pods on the target node: PODS, or fewer if the node has no room for PODS pods.
    Return the number."""
    found = t.wait.until(
        lambda: allocatable_pods(t, node), timeout="2m", what=f"{node.name} reports its allocatable pods"
    )
    allocatable = int(found)
    room = allocatable - len(t.k8s.pods(node=node)) - 2
    pods = min(PODS, room)
    if pods < MIN_PODS:
        raise RuntimeError(
            f"{node.name} has room for {room} pods ({allocatable} allocatable); the test needs"
            f" {MIN_PODS} or more. Remove pods from the node, then run the test again"
        )
    t.k8s.apply(pause_set("Deployment", "work", pods, {"nodeSelector": {"kubernetes.io/hostname": node.name}}))
    t.wait.until(
        lambda: running(t, node) == pods,
        timeout="15m",
        what=f"{pods} work pods run on {node.name}",
        status=lambda: f"{running(t, node)} run",
    )
    t.log(f"{pods} work pods run on {node.name}")
    return pods


def running(t: Test, node: Node) -> int:
    return len(t.k8s.running_pods(NAMESPACE, label_selector="app=work", node=node))


def wait_programmed(t: Test, node: Node) -> None:
    """Wait until the node has a KUBE-SVC chain for each Service that has an endpoint (tolerance: 20
    chains), and until the NAT table stops growing. Then record the size of the table."""
    sizes: list[dict[str, int]] = []
    t.wait.until(
        lambda: programmed(t, node, sizes),
        timeout="30m",
        interval=20,
        what="kube-proxy has programmed the rules",
        status=lambda: sizes[-1] if sizes else None,
    )
    for name, value in sizes[-1].items():
        t.metric(name.replace(" ", "_").replace("-", "_").lower() + "_before", value, node=node)
    version = node.run("iptables --version", sudo=True).stdout.strip()  # /usr/sbin is not in the PATH of the SSH user
    t.log(f"{node.name}: {version}; NAT table: {sizes[-1]}")
    if "legacy" not in version:
        t.log(
            "NOTE: the node does not use iptables-legacy. Without full-table writes under the xtables"
            " lock, v0.8.6 can pass"
        )


def has_address(endpoints: dict[str, Any]) -> bool:
    """True if the Endpoints object has a ready address in its first subset."""
    subsets = endpoints.get("subsets") or [{}]
    addresses = subsets[0].get("addresses") or [{}]
    return bool(addresses[0].get("ip"))


def programmed(t: Test, node: Node, sizes: list[dict[str, int]]) -> bool:
    """Append the rule counts to `sizes`. Return True if the KUBE-SVC chains cover the endpoints and
    the NAT table did not change in the last three counts."""
    listed = t.k8s.list("v1", "Endpoints", all_namespaces=True)
    endpoints = sum(1 for e in listed if has_address(e))
    sizes.append(rules(node))
    last = [s["nat lines"] for s in sizes[-3:]]
    return sizes[-1]["KUBE-SVC chains"] >= endpoints - 20 and len(last) == 3 and len(set(last)) == 1


def rules(node: Node) -> dict[str, int]:
    """The number of lines in the NAT table, and the number of KUBE-SVC, CNI-DN and CNI-SN chains."""
    cmd = (
        "iptables-save -t nat > /run/ktest-nat.txt; wc -l < /run/ktest-nat.txt;"
        ' for c in KUBE-SVC CNI-DN CNI-SN; do grep -c "^:$c-" /run/ktest-nat.txt; done;'
        " rm -f /run/ktest-nat.txt"
    )
    values = [int(v) for v in node.run(cmd, timeout=300, sudo=True).lines()]
    return dict(zip(("nat lines", "KUBE-SVC chains", "CNI-DN chains", "CNI-SN chains"), values))


# The actions.


def stop_pods(t: Test, node: Node, pods: int) -> None:
    """Scale the work pods to 0, and check that they are gone within the kubelet CNI limit."""
    with t.step(f"stop the {pods} work pods", node=node):
        started = time.monotonic()
        t.k8s.scale("Deployment", "work", NAMESPACE, 0)
        gone: dict[str, float] = {}  # the seconds until each pod is gone
        present = {p.name for p in t.k8s.pods(NAMESPACE, label_selector="app=work")}
        t.wait.until(
            lambda: all_gone(t, started, present, gone),
            timeout="10m",
            interval=2,
            what="the work pods are gone",
            check=False,
            status=lambda: f"{len(present)} left",
        )
        t.log(f"{len(gone)} pods are gone. {len(present)} are left.")
    times = sorted(gone.values())
    if times:
        t.metric("pods_terminating_median", statistics.median(times), unit="s", node=node)
        t.metric("pods_terminating_max", times[-1], unit="s", node=node)
    t.check(
        f"all {pods} pods are gone within {KUBELET_CNI_LIMIT:.0f}s",
        len(times) == pods and times[-1] <= KUBELET_CNI_LIMIT,
        node=node,
        evidence={
            "gone": len(times),
            "median": statistics.median(times) if times else None,
            "max": times[-1] if times else None,
        },
    )


def all_gone(t: Test, started: float, present: set[str], gone: dict[str, float]) -> bool:
    """Record in `gone` the pods that left `present` since the last call. Return True if no pod is left."""
    now = {p.name for p in t.k8s.pods(NAMESPACE, label_selector="app=work")}
    for name in present - now:
        gone[name] = round(time.monotonic() - started, 1)
    present.intersection_update(now)
    return not present


def reboot(t: Test, node: Node, pods: int, reboot_command: str, cni_hold_label: str) -> None:
    """Reboot the node (hold the CNI if a label is given), and check that the work pods run again."""
    down = others_not_ready(t, node)
    if not t.check("the other nodes are Ready before the reboot", not down, node=node, evidence={"down": down}):
        return
    if cni_hold_label:
        # Remove the label now. Set it again CNI_HOLD seconds after the new boot. If the test stops
        # first, the cleanup sets the label again.
        t.k8s.set_labels("v1", "Node", node.name, {cni_hold_label.partition("=")[0]: None})
        t.after_new_boot("release-the-cni", node, lambda: release(t, node, cni_hold_label), delay=CNI_HOLD)
        t.log(f"{node.name}: the label {cni_hold_label} is removed until {CNI_HOLD}s after the new boot")
    with t.step("reboot the node", node=node):
        start = (lambda: start_reboot(t, node, reboot_command)) if reboot_command else None
        boot = node.reboot(via=start, timeout="20m")
        returned = time.monotonic()
    with t.step("the pods run again", node=node):
        t.wait.node_ready(node, boot_id=boot.new_boot_id, timeout="15m")
        again = t.wait.until(
            lambda: running(t, node) == pods,
            timeout="15m",
            what=f"{pods} work pods run again",
            check=False,
            status=lambda: f"{running(t, node)} run",
        )
    after = time.monotonic() - returned if again else None
    if after is not None:
        t.metric("work_pods_run_after_reboot", after, unit="s", node=node)
    t.check(
        "all work pods run again within 15 min of the reboot",
        after is not None,
        node=node,
        evidence={"after": after, "not running": {p.name: p.state for p in t.k8s.pods(node=node) if not p.running}},
    )


def start_reboot(t: Test, node: Node, reboot_command: str) -> None:
    """Run the reboot command on this machine, with KTEST_NODE and KTEST_BOOT_ID."""
    t.shell(reboot_command, timeout="30m", env={"KTEST_NODE": node.name, "KTEST_BOOT_ID": node.boot_id()})


def others_not_ready(t: Test, node: Node) -> list[str]:
    """The names of the other nodes that are not Ready."""
    down = []
    others = t.nodes.others(node)
    if others is None:
        raise RuntimeError(f"{node.name} is not in the inventory")
    for other in others:
        status = t.k8s.node(other)
        if status is None or not status.ready:
            down.append(other.name)
    return down


def release(t: Test, node: Node, label: str) -> None:
    """Set the label "key=value" on the node again."""
    key, _, value = label.partition("=")
    t.k8s.set_labels("v1", "Node", node.name, {key: value})
    t.log(f"{node.name}: the label {label} is set again. The CNI can start.")


# The observation and the checks.


def watch(t: Test, node: Node, action: Callable[[], None], whole_boot: bool = False) -> None:
    """Observe the node while `action` runs. Continue until no portmap process has run for QUIET
    seconds: when kubelet stops a CNI call at its limit, portmap continues without a parent. Then
    check the results. The journal check starts at the start of the observation, or at the start of
    the boot with whole_boot (use it when the action reboots the node)."""
    before = rules(node)
    start = None if whole_boot else datetime.datetime.now(datetime.UTC)
    with t.observe(node, *SAMPLERS) as obs:
        action()
        with t.step("wait until portmap is quiet", node=node):
            since = [time.monotonic()]
            quiet = t.wait.until(
                lambda: is_quiet(node, since),
                timeout=QUIET_MAX,
                interval=1,
                what="portmap is quiet",
                check=False,
            )
    with t.step("check", node=node):
        ended = quiet is not None
        t.check(f"the portmap work ends: no portmap process for {QUIET:.0f}s within {QUIET_MAX}", ended, node=node)
        check_pileup(
            t, node, obs.summary("procs", node), obs.summary("cni_exec", node), obs.summary("xtables_lock", node)
        )
        check_errors(t, node, start, before)


def is_quiet(node: Node, since: list[float]) -> bool:
    """since[0]: the last time that a portmap process ran. Return True after QUIET seconds without one."""
    if node.processes(r"^portmap$"):
        since[0] = time.monotonic()
    return time.monotonic() - since[0] >= QUIET


def check_pileup(t: Test, node: Node, procs: ProcsSummary, execs: CniExecSummary, lock: LockSummary) -> None:
    """Check that no portmap or iptables processes pile up, and that each portmap call ends. The procs
    sampler counts the processes each 0.1 s. The cni_exec sampler records each process exactly."""
    at_once = execs.max_concurrent_by_program.get("portmap", 0)
    portmap = execs.by_program.get("portmap")
    longest = portmap.max if portmap else 0.0
    commands = sum(n for k, n in execs.by_parent.items() if k.endswith("<-portmap"))
    iptables = sum(n for k, n in procs.max_count.items() if k.startswith(("iptables", "ip6tables")))
    orphaned = procs.max_orphaned.get("portmap", 0)
    left = procs.last.get("portmap", 0)
    max_waiters = lock.max_waiters

    t.log("the maximum number of processes in each 5 s: iptables / ip6tables / portmap")
    for peak in procs.peaks:
        c = peak.count
        t.log(f"  +{peak.t:4.0f}s  {c.get('iptables', 0)} / {c.get('ip6tables', 0)} / {c.get('portmap', 0)}")
    calls = ", ".join(f"{k}: {v.count} (max {v.max:.1f}s)" for k, v in execs.by_cni_command.items())
    t.log(f"CNI calls: {calls}")
    t.log(f"processes by parent: {json.dumps(execs.by_parent)}")
    t.log(f"xtables lock: held by {json.dumps(lock.held_by_comm)}; maximum waiters {max_waiters}")
    t.metric("portmap_at_once", at_once, node=node)
    t.metric("iptables_commands_by_portmap", commands, node=node)
    t.metric("xtables_lock_max_waiters", max_waiters, node=node)
    t.metric("portmap_longest_call", longest, unit="s", node=node)

    t.check(
        f"no more than {MAX_PORTMAP_AT_ONCE} portmap processes at the same time",
        at_once <= MAX_PORTMAP_AT_ONCE,
        node=node,
        evidence={"at the same time": at_once, "calls": execs.by_cni_command},
    )
    t.check(
        f"each portmap call ends within {MAX_PORTMAP_CALL:.0f}s",
        longest <= MAX_PORTMAP_CALL,
        node=node,
        evidence={"longest": longest, "slowest": execs.longest},
    )
    t.check(
        f"no more than {MAX_IPTABLES_AT_ONCE} iptables and ip6tables processes at the same time",
        iptables <= MAX_IPTABLES_AT_ONCE,
        node=node,
        evidence=procs.max_count,
    )
    t.check(
        "no portmap process without a parent (kubelet did not stop a CNI call at its limit)",
        orphaned == 0,
        node=node,
        evidence={"maximum at the same time": orphaned},
    )
    t.check("no portmap process is left at the end", left == 0, node=node, evidence=procs.last)


def journal_count(node: Node, unit: str, text: str, since: datetime.datetime | None) -> int:
    """The number of entries of the unit in the current boot that match the text."""
    found = node.journal.entries(units=[unit], match=text, since=since)
    if found is None:
        raise RuntimeError(f"{node.name}: the journal has no entry of the current boot")
    return len(found.entries)


def check_errors(t: Test, node: Node, since: datetime.datetime | None, before: dict[str, int]) -> None:
    """Count the CNI errors of kubelet and containerd in the journal. Check that the DEL commands
    removed all CNI-DN and CNI-SN chains."""
    errors = {
        f"{unit}: {text}": journal_count(node, unit, text, since)
        for unit, text in (
            ("kubelet.service", "DeadlineExceeded"),
            ("kubelet.service", "failed to destroy network"),
            ("containerd.service", "failed to destroy network"),
        )
    }
    t.check(
        f"kubelet stopped no CNI call at its {KUBELET_CNI_LIMIT:.0f}s limit (no DeadlineExceeded)",
        errors["kubelet.service: DeadlineExceeded"] == 0,
        node=node,
        evidence=errors,
    )
    after = rules(node)
    t.check(
        "no CNI-DN or CNI-SN chain is left",
        after["CNI-DN chains"] <= before["CNI-DN chains"] and after["CNI-SN chains"] <= before["CNI-SN chains"],
        node=node,
        evidence={"before": before, "after": after},
    )
