"""The shared code of the portmap tests (portmap_v086_*.py and portmap_v087_*.py).

The problem: the portmap CNI plugin v0.8.6 has no `len(PortMaps) == 0` guard in its DEL command. The
guard came in v0.8.7 (containernetworking/plugins#509). Thus on v0.8.6 the DEL of each pod runs about
16 iptables commands, also for a pod without hostPorts. With iptables-legacy, each command writes the
full NAT table again while it holds the xtables lock. With 25,000 Services (about 125,000 NAT lines),
one command takes 70-100 ms. When many pods stop at the same time, their portmap processes wait in a
queue for the lock. In the lab (one worker, 4 CPUs) on v0.8.6:
  - 30 pods: 33 portmap processes at once, the longest call 42 s.
  - 80 pods: 83 at once, calls up to 99 s, pods Terminating up to 160 s.
  - 106 pods: kubelet stops CNI calls at its 120 s limit. The portmap processes continue without
    a parent (ppid 1), and kubelet logs DeadlineExceeded.
On v0.8.7 the same pods ran no portmap iptables commands, and the longest call was 3 s.

Note: the Debian package kubernetes-cni 0.8.7-00 contains the v0.8.6 plugins. Thus the tests use the
upstream release archives, and they check the sha256 of portmap.

The setup:
  1. Install the portmap version on the first node of the `workers` group. The undo puts the
     original portmap back.
  2. Add Services until the cluster has `services` of them (25,000 by default). Each Service has
     one endpoint, a pause pod on a node other than the target node.
  3. Start the work pods (pause, no hostPorts) on the target node, and wait until kube-proxy has
     programmed the rules.
Then the test stops the pods (delete test) or reboots the node (reboot test), and looks for a
pile-up of portmap and iptables processes.

After a reboot, the pile-up comes from the DELs: each sandbox ADD that fails because the CNI is not
ready yet causes a DEL. If the CNI is ready before the pods start, no DEL runs and v0.8.6 passes.
Thus the reboot test holds the CNI for `cni_hold` seconds after the boot (see `cni_hold_label`).

The site file can change the defaults in `vars.portmap` (see DEFAULTS).

Results on the lab node (beelink: cgroup v1, iptables-legacy, 124,852 NAT lines, 99 pods), 2026-12-09:
  v0.8.6 delete  FAIL: 99 portmap processes at once, portmap DEL median 112 s, 102 lock waiters,
                 DeadlineExceeded. The pods are gone after 179 s.
  v0.8.7 delete  pass: all pods gone in 78 s.
  v0.8.6 reboot  FAIL (Flannel held 120 s): 101 portmap processes and 89 iptables processes at once.
                 All pods run again only 3 min after Flannel starts.
  v0.8.7 reboot  pass (Flannel held 120 s): all pods run again 54 s after Flannel starts.
Without the hold, v0.8.6 failed once (Flannel was late by chance) and passed once.
The reboot tests ran without the startup hold script (flannel-first), as in prod.
"""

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
    "services": 25000,  # Services in the cluster after the setup
    "backends": 8,  # endpoint pods for the Services, on the other nodes
    "pods": 100,  # work pods on the target node (fewer if the node has no room)
    "cni_bin_dir": "/opt/cni/bin",
    "cni_conf_dir": "/etc/cni/net.d",
    "reboot_command": "",  # a command for reboot.Command; empty: systemctl reboot over SSH
    # A node label "key=value" that the CNI DaemonSet needs (for example lab/flannel=yes). The reboot
    # test removes it before the reboot and sets it again cni_hold seconds after the new boot. Then
    # the CNI is not ready while the pods start, each sandbox ADD fails, and kubelet runs a DEL for
    # it: this is the work that piles up. Empty: no hold; then a race decides if the CNI is late.
    "cni_hold_label": "",
    "cni_hold": 120,
}

PAUSE = "registry.k8s.io/pause:3.10"
MIN_PODS = 30  # the lab showed the pile-up with 30 pods
SAMPLERS = ("xtables_lock", "cni_exec", "procs")

# The limits. The values on v0.8.6 are far above them, the values on v0.8.7 are far below them.
MAX_PORTMAP_AT_ONCE = 10
MAX_PORTMAP_CALL = 30.0  # seconds
MAX_IPTABLES_AT_ONCE = 10
KUBELET_CNI_LIMIT = 120.0  # seconds; kubelet stops a CNI call after this time
QUIET = 20.0  # seconds: the window ends when no portmap process has run for this long...
QUIET_MAX = "15m"  # ...or after this time (then the check "the portmap work ends" fails)


@dataclass(frozen=True)
class Version:
    tag: str
    archive_sha256: str
    portmap_sha256: str
    cni_versions: tuple[str, ...] = ("0.1.0", "0.2.0", "0.3.0", "0.3.1", "0.4.0")  # CNI_COMMAND=VERSION

    @property
    def url(self) -> str:
        return (f"https://github.com/containernetworking/plugins/releases/download/{self.tag}/"
                f"cni-plugins-linux-amd64-{self.tag}.tgz")


V086 = Version("v0.8.6", "994fbfcdbb2eedcfa87e48d8edb9bb365f4e2747a7e47658482556c12fd9b2f5",
               "3ed19248914b652331c5356ffc048465afd38d8b37f80a11ff1433a8076192e1")
V087 = Version("v0.8.7", "977824932d5667c7a37aa6a3cbba40100a6873e7bd97e83e8be837e3e7afd0a8",
               "b9ef08b24776baf5db13cf3ea488b79180290510bb255e24c6280dba421dd67b")


def portmap_binary(version: Version) -> bytes:
    """portmap from the release archive. The archive is kept in ~/.cache/ktest/cni-plugins."""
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
    """The target node, the portmap version on it, and the load."""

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
        """The node must be ready and quiet before the test, or a slow result would not show portmap."""
        t, node = self.t, self.node
        t.preflight("the node is Ready",
                    lambda: t.wait.node_ready(node, timeout=0, on_timeout="return"),
                    timeout="5m",
                    node=node)
        t.preflight("each pod on the node runs",
                    lambda: t.wait.pods_settled(node, timeout=0, on_timeout="return"),
                    timeout="10m",
                    node=node)
        t.preflight("no portmap or iptables process waits on the node",
                    lambda: not node.processes(r"^(portmap|ip6?tables)"),
                    timeout="5m",
                    interval=2,
                    node=node,
                    evidence=lambda: [p.comm for p in node.processes(r"^(portmap|ip6?tables)")])

    def install_portmap(self) -> None:
        """Put the portmap of the version in place. The undo puts the original back."""
        node = self.node
        if node.run("uname -m").stdout.strip() != "x86_64":
            raise RuntimeError(f"{node.name} is not x86_64; the tests use the amd64 release")
        conf_dir = shlex.quote(self.settings.str("cni_conf_dir"))
        first = node.run(f"ls {conf_dir}/*.conf {conf_dir}/*.conflist 2>/dev/null | sort | head -n 1").stdout.strip()
        wanted = json.loads(node.run(f"cat {shlex.quote(first)}").stdout).get("cniVersion", "")
        if wanted not in self.version.cni_versions:
            raise RuntimeError(f"{first} has cniVersion {wanted!r}; portmap {self.version.tag} supports"
                               f" {', '.join(self.version.cni_versions)}")
        node.replace_file(self.settings.str("cni_bin_dir") + "/portmap", portmap_binary(self.version), mode="0755")
        self.t.log(f"{node.name}: portmap {self.version.tag} is installed ({first}: cniVersion {wanted})")

    def add_services(self) -> None:
        """Add one-port Services until the cluster has the wanted number. Each Service selects one of the
        backend pods, so kube-proxy writes rules for one endpoint. Deleting the namespace at cleanup
        deletes the Services and the pods."""
        t = self.t
        t.k8s.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": self.namespace}})
        have = len(t.k8s.list("v1", "Service", all_namespaces=True))
        add = max(0, self.settings.int("services") - have)
        t.log(f"the cluster has {have} Services; {add} are added")
        if not add:
            return
        backends = self.settings.int("backends")
        # Pause pods on the other nodes (also control-plane nodes); the Services select them by pod name.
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
            t.log(f"{min(first + 1000, add)} of {add} Services added")

    def start_pods(self) -> None:
        """Start the work pods on the target node: the wanted number, or the room on the node."""
        t, node = self.t, self.node
        allocatable = int((t.k8s.get("v1", "Node", node.name) or Json()).str("status", "allocatable", "pods"))
        room = allocatable - len(t.k8s.pods(node=node)) - 2
        self.pods = min(self.settings.int("pods"), room)
        if self.pods < MIN_PODS:
            raise RuntimeError(f"{node.name} has room for {room} pods ({allocatable} allocatable); the test needs"
                               f" {MIN_PODS} or more. Remove pods from the node and run again")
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
        """Wait until the node has a KUBE-SVC chain for each Service with an endpoint (plus or minus 20),
        and the NAT table stops growing. Then record the size of the table."""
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
            t.log("NOTE: the node does not use iptables-legacy. Without full-table rewrites under the xtables"
                  " lock, v0.8.6 may not show the pile-up")

    def rules(self) -> dict[str, int]:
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
        # Without this, the thousands of Services in the namespace add too many env vars (E2BIG).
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


def watch(t: Test, setup: Setup, action: Callable[[], float | None]) -> Observation:
    """Observe the node while `action` runs and until no portmap process has run for QUIET seconds
    (the pods can be done before their portmap work is: when kubelet stops a CNI call at its limit,
    portmap continues without a parent). Then check the result. `action` returns the seconds it took
    (the journal is read from then on), or None to read the journal of the whole boot."""
    node = setup.node
    before = setup.rules()
    with t.observe(node, *SAMPLERS) as obs:
        took = action()
        with t.step("wait until portmap is quiet", node=node):
            quiet = _wait_quiet(t, node)
    with t.step("check", node=node):
        t.check(f"the portmap work ends: no portmap process for {QUIET:.0f}s within {QUIET_MAX}", quiet, node=node)
        check_pileup(t, node, obs)
        check_errors(t, setup, took, before)
    return obs


def _wait_quiet(t: Test, node: Node) -> bool:
    since = [time.monotonic()]

    def quiet() -> bool:
        if node.run("pgrep -x portmap", check=False, timeout=30).ok:
            since[0] = time.monotonic()
        return time.monotonic() - since[0] >= QUIET

    return t.wait.until(quiet, timeout=QUIET_MAX, interval=1, what="portmap is quiet", on_timeout="return") is not None


def check_pileup(t: Test, node: Node, obs: Observation) -> None:
    """No pile-up of portmap or iptables processes, and no portmap call that is stopped by kubelet or
    does not end. procs counts the processes each 0.1 s; cni_exec has each process exactly."""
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

    t.log("each 5 s, the most processes at once: iptables / ip6tables / portmap")
    for peak in procs.objs("peaks"):
        c = peak.obj("count")
        t.log(f"  +{peak.float('t'):4.0f}s  {c.int('iptables', default=0)} / {c.int('ip6tables', default=0)}"
              f" / {c.int('portmap', default=0)}")
    t.log(f"CNI calls: {json.dumps(execs.obj('by_cni_command'))}")
    t.log(f"processes by parent: {json.dumps(by_parent)}")
    t.log(f"xtables lock: held by {json.dumps(lock.obj('held_by_comm'))};"
          f" most waiters {lock.float('max_waiters', default=0.0):.0f}")
    for name, value in (("portmap_at_once", at_once), ("iptables_commands_by_portmap", commands),
                        ("xtables_lock_max_waiters", lock.float("max_waiters", default=0.0))):
        t.metric(name, value, node=node)
    t.metric("portmap_longest_call", longest, unit="s", node=node)

    t.check(f"no more than {MAX_PORTMAP_AT_ONCE} portmap processes at once",
            at_once <= MAX_PORTMAP_AT_ONCE,
            node=node,
            evidence={
                "at once": at_once,
                "calls": execs.obj("by_cni_command")
            })
    t.check(f"each portmap call ends within {MAX_PORTMAP_CALL:.0f}s",
            longest <= MAX_PORTMAP_CALL,
            node=node,
            evidence={
                "longest": longest,
                "slowest": execs.list("longest", default=[])
            })
    t.check(f"no more than {MAX_IPTABLES_AT_ONCE} iptables and ip6tables processes at once",
            iptables <= MAX_IPTABLES_AT_ONCE,
            node=node,
            evidence=counts)
    t.check("no portmap process without a parent (kubelet did not stop a CNI call at its limit)",
            orphaned == 0,
            node=node,
            evidence={"most at once": orphaned})
    t.check("no portmap process is left at the end", left == 0, node=node, evidence=procs.obj("last"))


def check_errors(t: Test, setup: Setup, took: float | None, before: dict[str, int]) -> None:
    """kubelet's CNI errors in this boot since the window started, and leaked chains."""
    node = setup.node
    errors: dict[str, int] = {}
    for unit, text in (("kubelet", "DeadlineExceeded"), ("kubelet", "failed to destroy network"),
                       ("containerd", "failed to destroy network")):
        since = f"--since=-{int(took or 0) + 600}s" if took is not None else ""
        cmd = f"journalctl -b -u {unit} {since} --no-pager | grep -c {shlex.quote(text)}"
        value = node.run(cmd, check=False, timeout=120).stdout.strip()
        errors[f"{unit}: {text}"] = int(value) if value.isdigit() else 0
    t.check(f"kubelet stopped no CNI call at its {KUBELET_CNI_LIMIT:.0f}s limit (no DeadlineExceeded)",
            errors["kubelet: DeadlineExceeded"] == 0,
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
    """Stop all work pods at once (scale to 0), and look for the pile-up while the pods go."""
    setup = Setup(t, version)
    setup.run()

    def stop_pods() -> float | None:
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
        return time.monotonic() - started

    watch(t, setup, stop_pods)


def _watch_pods_go(t: Test, setup: Setup, started: float) -> dict[str, float]:
    """Poll each 2 s until no work pod is left (10 min at most). Return the seconds until each pod was gone."""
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
    t.log(f"{len(gone)} pods gone; {len(present)} left")
    return gone


def reboot_test(t: Test, version: Version) -> None:
    """Reboot the node with the work pods on it. Look for the pile-up while the pods start again. The
    samplers record from early in the boot (before containerd)."""
    setup = Setup(t, version)
    setup.run()
    command = setup.settings.str("reboot_command")
    method: reboot.RebootMethod = reboot.Command(command) if command else reboot.Ssh()

    def reboot_node() -> None:  # the errors of the whole new boot count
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

    watch(t, setup, reboot_node)


def hold(t: Test, node: Node, label: str, delay: int) -> None:
    """Remove the label now and set it again `delay` seconds after the new boot."""
    key, _, value = label.partition("=")
    on: JSON = {"metadata": {"labels": {key: value}}}
    t.k8s.patch("v1", "Node", node.name, {"metadata": {"labels": {key: None}}}, undo=on)

    def release() -> None:
        t.k8s.patch("v1", "Node", node.name, on, undo=False)
        t.log(f"{node.name}: the label {label} is set again; the CNI can start")

    t.after_new_boot("release-the-cni", node, release, delay=delay)
    t.log(f"{node.name}: the label {label} is removed until {delay}s after the new boot")
