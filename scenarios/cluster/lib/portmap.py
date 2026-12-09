"""Shared code for the portmap tests (portmap_v086_*.py and portmap_v087_*.py).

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
  1. Install the portmap version on the first node of the `workers` group. The undo installs the
     original portmap again.
  2. Add Services until the cluster has `services` Services (default: 25,000). Each Service has one
     endpoint: a pause pod on a node that is not the target node.
  3. Start the work pods on the target node. These are pause pods without hostPorts.
  4. Wait until kube-proxy has written the rules.
Then the delete test stops the pods, or the reboot test reboots the node. The test looks for a
pile-up of portmap and iptables processes.

The reboot test:
After a reboot, the pile-up comes from DEL commands. When the CNI is not ready, the sandbox ADD of a
pod fails, and kubelet runs a DEL for the failed sandbox. If the CNI is ready before the pods start,
no DEL runs, and v0.8.6 passes. For this reason, the reboot test holds the CNI for `cni_hold`
seconds after the boot (see `cni_hold_label`).

The site file can change the defaults in `vars.portmap` (see DEFAULTS).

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

from ktest import JSON, Json, Node, Observation, Test, reboot

DEFAULTS: JSON = {
    "services": 25000,  # the number of Services in the cluster after the setup
    "backends": 8,  # the number of endpoint pods for the Services (on the other nodes)
    "pods": 100,  # the number of work pods on the target node (fewer if the node has no room)
    "cni_bin_dir": "/opt/cni/bin",
    "cni_conf_dir": "/etc/cni/net.d",
    "reboot_command": "",  # the command for reboot.Command. Empty: systemctl reboot through SSH.
    # A node label "key=value" that the CNI DaemonSet needs, for example lab/flannel=yes. The reboot
    # test removes the label before the reboot. It sets the label again cni_hold seconds after the
    # new boot. While the label is removed, the CNI is not ready and each sandbox ADD fails. Then
    # kubelet runs a DEL for each failed sandbox. These DEL commands cause the pile-up.
    # Empty: no hold. Then the result depends on whether the CNI is late by chance.
    "cni_hold_label": "",
    "cni_hold": 120,
}

PAUSE = "registry.k8s.io/pause:3.10"
MIN_PODS = 30  # the lab showed the pile-up with 30 pods
SAMPLERS = ("xtables_lock", "cni_exec", "procs")

# The limits. On v0.8.6, the measured values are much higher. On v0.8.7, they are much lower.
MAX_PORTMAP_AT_ONCE = 10
MAX_PORTMAP_CALL = 30.0  # seconds
MAX_IPTABLES_AT_ONCE = 10
KUBELET_CNI_LIMIT = 120.0  # seconds. After this time, kubelet stops a CNI call.
QUIET = 20.0  # seconds. The observation ends when no portmap process has run for this time,
QUIET_MAX = "15m"  # or at this time. Then the check "the portmap work ends" fails.


@dataclass(frozen=True)
class Version:
    tag: str
    archive_sha256: str
    portmap_sha256: str
    cni_versions: tuple[str, ...] = ("0.1.0", "0.2.0", "0.3.0", "0.3.1", "0.4.0")  # from CNI_COMMAND=VERSION

    @property
    def url(self) -> str:
        return (f"https://github.com/containernetworking/plugins/releases/download/{self.tag}/"
                f"cni-plugins-linux-amd64-{self.tag}.tgz")


V086 = Version("v0.8.6", "994fbfcdbb2eedcfa87e48d8edb9bb365f4e2747a7e47658482556c12fd9b2f5",
               "3ed19248914b652331c5356ffc048465afd38d8b37f80a11ff1433a8076192e1")
V087 = Version("v0.8.7", "977824932d5667c7a37aa6a3cbba40100a6873e7bd97e83e8be837e3e7afd0a8",
               "b9ef08b24776baf5db13cf3ea488b79180290510bb255e24c6280dba421dd67b")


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


class Setup:
    """The target node, its portmap version and the load."""

    def __init__(self, t: Test, version: Version) -> None:
        self.t = t
        self.version = version
        self.settings = t.settings("portmap", DEFAULTS)
        self.node: Node = t.nodes.group("workers")[0]
        self.namespace = "ktest-portmap-" + t.run_id[-4:]
        self.pods = 0

    def run(self) -> None:
        with self.t.step("preflight", node=self.node):
            self.preflight()
        with self.t.step("install portmap " + self.version.tag, node=self.node):
            self.install_portmap()
        with self.t.step("add the Services", node=self.node):
            self.add_services()
        with self.t.step("start the work pods", node=self.node):
            self.start_pods()
        with self.t.step("wait until kube-proxy programs the rules", node=self.node):
            self.wait_programmed()

    def preflight(self) -> None:
        """Make sure that the node is ready and that no CNI work is in progress. If not, a slow
        result can have a cause other than portmap."""
        t, node = self.t, self.node
        t.wait.node_ready(node, timeout="5m")
        t.wait.pods_settled(node, timeout="10m")
        t.wait.until(lambda: not node.processes(r"^(portmap|ip6?tables)$"),
                     timeout="5m",
                     interval=2,
                     what="no portmap or iptables process runs on the node")

    def install_portmap(self) -> None:
        """Install portmap of the test version. The undo installs the original portmap again."""
        node = self.node
        if node.run("uname -m").stdout.strip() != "x86_64":
            raise RuntimeError(f"{node.name} is not x86_64; the tests use the amd64 release")
        conf_dir = shlex.quote(self.settings.str("cni_conf_dir"))
        first = node.run(f"ls {conf_dir}/*.conf {conf_dir}/*.conflist 2>/dev/null | sort | head -n 1").stdout.strip()
        wanted = json.loads(node.file(first) or "{}").get("cniVersion", "")
        if wanted not in self.version.cni_versions:
            raise RuntimeError(f"{first} has cniVersion {wanted!r}; portmap {self.version.tag} supports"
                               f" {', '.join(self.version.cni_versions)}")
        node.replace_file(self.settings.str("cni_bin_dir") + "/portmap", portmap_binary(self.version), mode="0755")
        self.t.log(f"{node.name}: portmap {self.version.tag} is installed ({first}: cniVersion {wanted})")

    def add_services(self) -> None:
        """Add Services with one port until the cluster has the specified number. Each Service selects
        one backend pod. As a result, kube-proxy writes the rules for one endpoint for each Service.
        At cleanup, ktest deletes the namespace. This also deletes the Services and the pods."""
        t = self.t
        t.k8s.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": self.namespace}})
        have = len(t.k8s.list("v1", "Service", all_namespaces=True))
        add = max(0, self.settings.int("services") - have)
        t.log(f"the cluster has {have} Services. The test adds {add}.")
        if not add:
            return
        backends = self.settings.int("backends")
        # Pause pods on the other nodes, also on control-plane nodes. The Services select them by pod name.
        spec: JSON = {
            "affinity":
            _not_on(self.node.name),
            "tolerations": [{
                "key": key,
                "operator": "Exists",
                "effect": "NoSchedule"
            } for key in ("node-role.kubernetes.io/master", "node-role.kubernetes.io/control-plane")],
        }
        t.k8s.apply(_pause_set("StatefulSet", "backend", self.namespace, backends, spec), undo=False)
        t.wait.until(lambda: len(t.k8s.running_pods(self.namespace, selector="app=backend")) == backends,
                     timeout="10m",
                     what=f"{backends} backend pods run")
        for first in range(0, add, 1000):
            t.k8s.apply([_service(i, self.namespace, backends) for i in range(first, min(first + 1000, add))],
                        undo=False)
            t.log(f"{min(first + 1000, add)} of {add} Services are added")

    def start_pods(self) -> None:
        """Start the work pods on the target node. The number is `pods`, or less if the node has less
        room."""
        t, node = self.t, self.node
        allocatable = int((node.k8s_object() or Json()).str("status", "allocatable", "pods"))
        room = allocatable - len(t.k8s.pods(node=node)) - 2
        self.pods = min(self.settings.int("pods"), room)
        if self.pods < MIN_PODS:
            raise RuntimeError(f"{node.name} has room for {room} pods ({allocatable} allocatable); the test needs"
                               f" {MIN_PODS} or more. Remove pods from the node, then run the test again")
        spec: JSON = {"nodeSelector": {"kubernetes.io/hostname": node.name}}
        t.k8s.apply(_pause_set("Deployment", "work", self.namespace, self.pods, spec), undo=False)
        t.wait.until(lambda: self.running() == self.pods,
                     timeout="15m",
                     what=f"{self.pods} work pods run on {node.name}",
                     status=lambda: f"{self.running()} run")
        t.log(f"{self.pods} work pods run on {node.name}")

    def running(self) -> int:
        return len(self.t.k8s.running_pods(self.namespace, selector="app=work", node=self.node))

    def wait_programmed(self) -> None:
        """Wait until the node has a KUBE-SVC chain for each Service that has an endpoint (tolerance: 20
        chains), and the NAT table stops growing. Then record the size of the table."""
        t = self.t
        sizes: list[dict[str, int]] = []

        def programmed() -> bool:
            endpoints = sum(1 for e in t.k8s.list("v1", "Endpoints", all_namespaces=True)
                            if e.str("subsets", 0, "addresses", 0, "ip", default=""))
            sizes.append(self.rules())
            last = [s["nat lines"] for s in sizes[-3:]]
            return sizes[-1]["KUBE-SVC chains"] >= endpoints - 20 and len(last) == 3 and len(set(last)) == 1

        t.wait.until(programmed,
                     timeout="30m",
                     interval=20,
                     what="kube-proxy has programmed the rules",
                     status=lambda: sizes[-1] if sizes else None)
        for name, value in sizes[-1].items():
            t.metric(name.replace(" ", "_").replace("-", "_").lower() + "_before", value, node=self.node)
        version = self.node.run("iptables --version").stdout.strip()
        t.log(f"{self.node.name}: {version}; NAT table: {sizes[-1]}")
        if "legacy" not in version:
            t.log("NOTE: the node does not use iptables-legacy. Without full-table writes under the xtables"
                  " lock, v0.8.6 can pass")

    def rules(self) -> dict[str, int]:
        """The number of lines in the NAT table, and the number of KUBE-SVC, CNI-DN and CNI-SN chains."""
        cmd = ("iptables-save -t nat > /run/ktest-nat.txt; wc -l < /run/ktest-nat.txt;"
               " for c in KUBE-SVC CNI-DN CNI-SN; do grep -c \"^:$c-\" /run/ktest-nat.txt; done;"
               " rm -f /run/ktest-nat.txt")
        values = [int(v) for v in self.node.run(cmd, timeout=300).lines()]
        return dict(zip(("nat lines", "KUBE-SVC chains", "CNI-DN chains", "CNI-SN chains"), values))


def _not_on(node: str) -> JSON:
    term: JSON = {"matchExpressions": [{"key": "kubernetes.io/hostname", "operator": "NotIn", "values": [node]}]}
    return {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [term]}}}


def _pause_set(kind: str, name: str, namespace: str, replicas: int, spec: JSON) -> JSON:
    """A Deployment or StatefulSet of pause pods with the label app=<name>."""
    pod: JSON = {
        **spec,
        "terminationGracePeriodSeconds":
        1,
        # Without this setting, the Services in the namespace add too many environment variables (E2BIG).
        "enableServiceLinks":
        False,
        "containers": [{
            "name": "pause",
            "image": PAUSE,
            "ports": [{
                "containerPort": 8080
            }],
            "resources": {
                "requests": {
                    "cpu": "1m",
                    "memory": "4Mi"
                }
            },
        }],
    }
    body: JSON = {
        "replicas": replicas,
        "selector": {
            "matchLabels": {
                "app": name
            }
        },
        "template": {
            "metadata": {
                "labels": {
                    "app": name
                }
            },
            "spec": pod
        },
    }
    if kind == "StatefulSet":
        body.update({"serviceName": name, "podManagementPolicy": "Parallel"})
    return {"apiVersion": "apps/v1", "kind": kind, "metadata": {"name": name, "namespace": namespace}, "spec": body}


def _service(i: int, namespace: str, backends: int) -> JSON:
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {
            "name": f"svc-{i}",
            "namespace": namespace
        },
        "spec": {
            "selector": {
                "statefulset.kubernetes.io/pod-name": f"backend-{i % backends}"
            },
            "ports": [{
                "port": 80,
                "targetPort": 8080
            }],
        },
    }


def watch(t: Test, setup: Setup, action: Callable[[], None], whole_boot: bool = False) -> Observation:
    """Observe the node while `action` runs. Continue until no portmap process has run for QUIET
    seconds. The portmap work can continue after the pods are done: when kubelet stops a CNI call at
    its limit, portmap continues without a parent. Then check the results. The journal check starts
    at the start of the observation. With whole_boot, it starts at the start of the boot. Use
    whole_boot when the action reboots the node."""
    node = setup.node
    before = setup.rules()
    start = None if whole_boot else datetime.datetime.now(datetime.UTC)
    with t.observe(node, *SAMPLERS) as obs:
        action()
        with t.step("wait until portmap is quiet", node=node):
            quiet = _wait_quiet(t, node)
    with t.step("check", node=node):
        t.check(f"the portmap work ends: no portmap process for {QUIET:.0f}s within {QUIET_MAX}", quiet, node=node)
        check_pileup(t, node, obs)
        check_errors(t, setup, start, before)
    return obs


def _wait_quiet(t: Test, node: Node) -> bool:
    """True when no portmap process has run for QUIET seconds. False after QUIET_MAX."""
    since = [time.monotonic()]

    def quiet() -> bool:
        if node.run("pgrep -x portmap", check=False, timeout=30).ok:
            since[0] = time.monotonic()
        return time.monotonic() - since[0] >= QUIET

    return t.wait.until(quiet, timeout=QUIET_MAX, interval=1, what="portmap is quiet", on_timeout="return") is not None


def check_pileup(t: Test, node: Node, obs: Observation) -> None:
    """Check that no portmap or iptables processes pile up, and that each portmap call ends. The procs
    sampler counts the processes each 0.1 s. The cni_exec sampler records each process exactly."""
    procs = obs.summary("procs", node)
    execs = obs.summary("cni_exec", node)
    lock = obs.summary("xtables_lock", node)
    at_once = execs.obj("max_concurrent_by_program").int("portmap", default=0)
    longest = execs.obj("by_program", "portmap").float("max", default=0.0)
    by_parent = execs.obj("by_parent")
    commands = sum(by_parent.int(k) for k in by_parent if k.endswith("<-portmap"))
    counts = procs.obj("max_count")
    iptables = sum(counts.int(k) for k in counts if k.startswith(("iptables", "ip6tables")))
    orphaned = procs.obj("max_orphaned").int("portmap", default=0)
    left = procs.obj("last").int("portmap", default=0)

    t.log("the maximum number of processes in each 5 s: iptables / ip6tables / portmap")
    for peak in procs.objs("peaks"):
        c = peak.obj("count")
        t.log(f"  +{peak.float('t'):4.0f}s  {c.int('iptables', default=0)} / {c.int('ip6tables', default=0)}"
              f" / {c.int('portmap', default=0)}")
    t.log(f"CNI calls: {json.dumps(execs.obj('by_cni_command'))}")
    t.log(f"processes by parent: {json.dumps(by_parent)}")
    t.log(f"xtables lock: held by {json.dumps(lock.obj('held_by_comm'))};"
          f" maximum waiters {lock.float('max_waiters', default=0.0):.0f}")
    for name, value in (("portmap_at_once", at_once), ("iptables_commands_by_portmap", commands),
                        ("xtables_lock_max_waiters", lock.float("max_waiters", default=0.0))):
        t.metric(name, value, node=node)
    t.metric("portmap_longest_call", longest, unit="s", node=node)

    t.check(f"no more than {MAX_PORTMAP_AT_ONCE} portmap processes at the same time",
            at_once <= MAX_PORTMAP_AT_ONCE,
            node=node,
            evidence={
                "at the same time": at_once,
                "calls": execs.obj("by_cni_command")
            })
    t.check(f"each portmap call ends within {MAX_PORTMAP_CALL:.0f}s",
            longest <= MAX_PORTMAP_CALL,
            node=node,
            evidence={
                "longest": longest,
                "slowest": execs.list("longest", default=[])
            })
    t.check(f"no more than {MAX_IPTABLES_AT_ONCE} iptables and ip6tables processes at the same time",
            iptables <= MAX_IPTABLES_AT_ONCE,
            node=node,
            evidence=counts)
    t.check("no portmap process without a parent (kubelet did not stop a CNI call at its limit)",
            orphaned == 0,
            node=node,
            evidence={"maximum at the same time": orphaned})
    t.check("no portmap process is left at the end", left == 0, node=node, evidence=procs.obj("last"))


def check_errors(t: Test, setup: Setup, since: datetime.datetime | None, before: dict[str, int]) -> None:
    """Count the CNI errors of kubelet and containerd in the journal. Check that the DEL commands
    removed all CNI-DN and CNI-SN chains."""
    node = setup.node
    errors = {
        f"{unit}: {text}": node.journal(units=[unit], grep=text, since=since).matched
        for unit, text in (("kubelet.service", "DeadlineExceeded"), ("kubelet.service", "failed to destroy network"),
                           ("containerd.service", "failed to destroy network"))
    }
    t.check(f"kubelet stopped no CNI call at its {KUBELET_CNI_LIMIT:.0f}s limit (no DeadlineExceeded)",
            errors["kubelet.service: DeadlineExceeded"] == 0,
            node=node,
            evidence=errors)
    after = setup.rules()
    t.check("no CNI-DN or CNI-SN chain is left behind",
            after["CNI-DN chains"] <= before["CNI-DN chains"] and after["CNI-SN chains"] <= before["CNI-SN chains"],
            node=node,
            evidence={
                "before": before,
                "after": after
            })


def delete_test(t: Test, version: Version) -> None:
    """Stop all work pods at the same time (scale to 0). Look for the pile-up while the pods stop."""
    setup = Setup(t, version)
    setup.run()

    def stop_pods() -> None:
        with t.step(f"stop the {setup.pods} work pods", node=setup.node):
            started = time.monotonic()
            t.k8s.scale("Deployment", "work", setup.namespace, 0)
            gone = _watch_pods_go(t, setup, started)
        times = sorted(gone.values())
        if times:
            t.metric("pods_terminating_median", statistics.median(times), unit="s", node=setup.node)
            t.metric("pods_terminating_max", times[-1], unit="s", node=setup.node)
        t.check(f"all {setup.pods} pods are gone within {KUBELET_CNI_LIMIT:.0f}s",
                len(times) == setup.pods and times[-1] <= KUBELET_CNI_LIMIT,
                node=setup.node,
                evidence={
                    "gone": len(times),
                    "median": statistics.median(times) if times else None,
                    "max": times[-1] if times else None
                })

    watch(t, setup, stop_pods)


def _watch_pods_go(t: Test, setup: Setup, started: float) -> dict[str, float]:
    """Poll each 2 s until no work pod is left (maximum 10 min). Return the seconds until each pod
    was gone."""
    gone: dict[str, float] = {}
    present = {p.name for p in t.k8s.pods(setup.namespace, selector="app=work")}

    def all_gone() -> bool:
        nonlocal present
        now = {p.name for p in t.k8s.pods(setup.namespace, selector="app=work")}
        for name in present - now:
            gone[name] = round(time.monotonic() - started, 1)
        present = now
        return not present

    t.wait.until(all_gone,
                 timeout="10m",
                 interval=2,
                 what="the work pods are gone",
                 on_timeout="return",
                 status=lambda: f"{len(present)} left")
    t.log(f"{len(gone)} pods are gone. {len(present)} are left.")
    return gone


def reboot_test(t: Test, version: Version) -> None:
    """Reboot the node that has the work pods. Look for the pile-up while the pods start again. The
    samplers record from early in the boot, before containerd starts."""
    setup = Setup(t, version)
    setup.run()
    command = setup.settings.str("reboot_command")
    method: reboot.RebootMethod = reboot.Command(command) if command else reboot.Ssh()

    def reboot_node() -> None:
        node = setup.node
        if label := setup.settings.str("cni_hold_label"):
            hold(t, node, label, setup.settings.int("cni_hold"))
        with t.step("reboot the node", node=node):
            boot = node.reboot(via=method, timeout="20m")
            returned = time.monotonic()
        with t.step("the pods run again", node=node):
            t.wait.node_ready(node, boot_id=boot.new_boot_id, timeout="15m")
            again = t.wait.until(lambda: setup.running() == setup.pods,
                                 timeout="15m",
                                 what=f"{setup.pods} work pods run again",
                                 on_timeout="return",
                                 status=lambda: f"{setup.running()} run")
        after = time.monotonic() - returned if again else None
        if after is not None:
            t.metric("work_pods_run_after_reboot", after, unit="s", node=node)
        t.check("all work pods run again within 15 min of the reboot",
                after is not None,
                node=node,
                evidence={
                    "after": after,
                    "not running": {
                        p.name: p.state
                        for p in t.k8s.pods(node=node) if not p.running
                    }
                })

    watch(t, setup, reboot_node, whole_boot=True)


def hold(t: Test, node: Node, label: str, delay: int) -> None:
    """Remove the label now. Set it again `delay` seconds after the new boot."""
    key, _, value = label.partition("=")
    on: JSON = {"metadata": {"labels": {key: value}}}
    t.k8s.patch("v1", "Node", node.name, {"metadata": {"labels": {key: None}}}, undo=on)

    def release() -> None:
        t.k8s.patch("v1", "Node", node.name, on, undo=False)
        t.log(f"{node.name}: the label {label} is set again. The CNI can start.")

    t.after_new_boot("release-the-cni", node, release, delay=delay)
    t.log(f"{node.name}: the label {label} is removed until {delay}s after the new boot")
