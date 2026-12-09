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

The site file can change the defaults in `vars.portmap` (see DEFAULTS).

Results on the lab node (beelink: cgroup v1, iptables-legacy, 124,852 NAT lines, 99 pods), 2026-12-09:
  v0.8.6 delete  FAIL: 99 portmap processes at once, portmap DEL median 112 s, 102 lock waiters,
                 DeadlineExceeded.
  v0.8.7 delete  pass: all pods gone in 78 s.
  v0.8.6 reboot  FAIL: 100 portmap processes, Flannel not ready for about 4 min (its iptables commands
                 wait in the same queue), orphaned portmap, all pods run again only after about 5 min.
  v0.8.7 reboot  pass: all pods run again about 1.5 min after the boot, 2 lock waiters at most.
The reboot tests ran without the startup hold script (flannel-first), as in prod.
"""

import base64
import hashlib
import io
import json
import pathlib
import shlex
import statistics
import tarfile
import threading
import time
import urllib.request
from dataclasses import dataclass

from ktest import JSON, Json, Node, Observation, Test, reboot

DEFAULTS: JSON = {
    "services": 25000,  # Services in the cluster after the setup
    "backends": 8,  # endpoint pods for the Services, on the other nodes
    "pods": 100,  # work pods on the target node (fewer if the node has no room)
    "cni_bin_dir": "/opt/cni/bin",
    "cni_conf_dir": "/etc/cni/net.d",
    "reboot_command": "",  # a command for reboot.Command; empty: systemctl reboot over SSH
}

PAUSE = "registry.k8s.io/pause:3.10"
MIN_PODS = 30  # the lab showed the pile-up with 30 pods
SAMPLERS = ("xtables_lock", "cni_exec")

# The limits. The values on v0.8.6 are far above them, the values on v0.8.7 are far below them.
MAX_PORTMAP_AT_ONCE = 10
MAX_PORTMAP_CALL = 30.0  # seconds
MAX_IPTABLES_AT_ONCE = 10
KUBELET_CNI_LIMIT = 120.0  # seconds; kubelet stops a CNI call after this time
QUIET = 20  # seconds: the window ends when portmap has been quiet for this long...
QUIET_MAX = "15m"  # ...or after this time (then the check "the portmap work ends" fails)


@dataclass(frozen=True)
class Version:
    tag: str
    archive_sha256: str
    portmap_sha256: str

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
            data = response.read()
        partial = archive.with_suffix(".part")
        partial.write_bytes(data)
        partial.rename(archive)
    data = archive.read_bytes()
    if hashlib.sha256(data).hexdigest() != version.archive_sha256:
        archive.unlink()
        raise RuntimeError(f"{version.url}: the sha256 is not {version.archive_sha256}")
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        member = tar.extractfile("./portmap")
        if member is None:
            raise RuntimeError(f"{version.url}: no portmap in the archive")
        binary = member.read()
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
        self.bin = self.settings.str("cni_bin_dir")

    def run(self) -> None:
        with self.t.step("install portmap " + self.version.tag, node=self.node):
            self.install_portmap()
        with self.t.step("add the Services", node=self.node):
            self.add_services()
        with self.t.step("start the work pods", node=self.node):
            self.start_pods()
        with self.t.step("wait until kube-proxy programs the rules", node=self.node):
            self.wait_programmed()

    def install_portmap(self) -> None:
        """Replace portmap with a rename, because a copy over a running binary fails ("Text file busy").
        The original stays as a hard link, and the undo renames it back."""
        node, bin_dir = self.node, shlex.quote(self.bin)
        if node.run("uname -m").stdout.strip() != "x86_64":
            raise RuntimeError(f"{node.name} is not x86_64; the tests use the amd64 release")
        new, orig = f"{bin_dir}/.portmap.ktest-new", f"{bin_dir}/.portmap.ktest-orig"
        guard = (
            f"if grep -q ' {self.bin}/portmap ' /proc/self/mountinfo; then"
            f" echo 'a file is mounted over {self.bin}/portmap' >&2; exit 3; fi\n"
            f"if [ -e {orig} ]; then echo '{orig} exists: an earlier run did not put portmap back' >&2; exit 3; fi")
        node.run(guard)
        sha = self.version.portmap_sha256
        upload = f"set -e\nbase64 -d > {new}\nchmod 0755 {new}\necho '{sha}  {new}' | sha256sum -c"
        node.run(upload,
                 stdin=base64.b64encode(portmap_binary(self.version)).decode(),
                 timeout=300,
                 undo=f"rm -f {new}")

        # portmap v0.8.x supports the CNI versions up to 0.4.0. The CNI config of the node must use one of them.
        supported = json.loads(node.run(f"CNI_COMMAND=VERSION {new}").stdout)["supportedVersions"]
        conf_dir = shlex.quote(self.settings.str("cni_conf_dir"))
        first = node.run(f"ls {conf_dir}/*.conf {conf_dir}/*.conflist 2>/dev/null | sort | head -n 1").stdout.strip()
        wanted = json.loads(node.run(f"cat {shlex.quote(first)}").stdout).get("cniVersion", "")
        if wanted not in supported:
            raise RuntimeError(f"{first} has cniVersion {wanted!r}; portmap {self.version.tag} supports {supported}")

        swap = f"set -e\nln {bin_dir}/portmap {orig}\nmv -f {new} {bin_dir}/portmap"
        restore = f"rm -f {new}\nif [ -e {orig} ]; then mv -f {orig} {bin_dir}/portmap; fi"
        node.run(swap, undo=restore)
        self.t.log(f"{node.name}: portmap {self.version.tag} is installed ({first}: cniVersion {wanted})")

    def add_services(self) -> None:
        """Add one-port Services until the cluster has the wanted number. Each Service selects one of the
        backend pods, so kube-proxy writes rules for one endpoint. Deleting the namespace at cleanup
        deletes the Services and the pods."""
        t = self.t
        t.k8s.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": self.namespace}})
        have = len(t.k8s.list("v1", "Service", all_namespaces=True))
        wanted = self.settings.int("services")
        add = max(0, wanted - have)
        t.log(f"the cluster has {have} Services; {add} are added")
        if not add:
            return
        backends = self.settings.int("backends")
        t.k8s.apply(self._backends(backends), undo=False)
        t.wait.until(lambda: len(t.k8s.running_pods(self.namespace, selector="app=backend")) == backends,
                     timeout="10m",
                     what=f"{backends} backend pods run")
        batch: list[JSON] = []
        for i in range(add):
            batch.append({
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {
                    "name": f"svc-{i}",
                    "namespace": self.namespace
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
            })
            if len(batch) == 1000 or i == add - 1:
                t.k8s.apply(batch, undo=False)
                batch = []
                t.log(f"{i + 1} of {add} Services added")

    def _backends(self, count: int) -> JSON:
        """A StatefulSet of pause pods on the nodes other than the target node. The Services select its
        pods by their pod-name labels."""
        return {
            "apiVersion": "apps/v1",
            "kind": "StatefulSet",
            "metadata": {
                "name": "backend",
                "namespace": self.namespace
            },
            "spec": {
                "replicas": count,
                "podManagementPolicy": "Parallel",
                "serviceName": "backend",
                "selector": {
                    "matchLabels": {
                        "app": "backend"
                    }
                },
                "template": {
                    "metadata": {
                        "labels": {
                            "app": "backend"
                        }
                    },
                    "spec": {
                        "affinity": {
                            "nodeAffinity": {
                                "requiredDuringSchedulingIgnoredDuringExecution": {
                                    "nodeSelectorTerms": [{
                                        "matchExpressions": [{
                                            "key": "kubernetes.io/hostname",
                                            "operator": "NotIn",
                                            "values": [self.node.name]
                                        }]
                                    }]
                                }
                            }
                        },
                        "tolerations": [{
                            "key": "node-role.kubernetes.io/master",
                            "operator": "Exists",
                            "effect": "NoSchedule"
                        }, {
                            "key": "node-role.kubernetes.io/control-plane",
                            "operator": "Exists",
                            "effect": "NoSchedule"
                        }],
                        **_pause_spec(),
                    },
                },
            },
        }

    def start_pods(self) -> None:
        """Start the work pods on the target node: the wanted number, or the room on the node."""
        t, node = self.t, self.node
        allocatable = int((t.k8s.get("v1", "Node", node.name) or Json()).str("status", "allocatable", "pods"))
        room = allocatable - len(t.k8s.pods(node=node)) - 2
        self.pods = min(self.settings.int("pods"), room)
        if self.pods < MIN_PODS:
            raise RuntimeError(f"{node.name} has room for {room} pods ({allocatable} allocatable); the test needs"
                               f" {MIN_PODS} or more. Remove pods from the node and run again")
        t.k8s.apply(self.work_deployment(self.pods), undo=False)
        t.wait.until(lambda: len(t.k8s.running_pods(self.namespace, selector="app=work", node=node)) == self.pods,
                     timeout="15m",
                     interval=5,
                     what=f"{self.pods} work pods run on {node.name}")
        t.log(f"{self.pods} work pods run on {node.name}")

    def work_deployment(self, replicas: int) -> JSON:
        return {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {
                "name": "work",
                "namespace": self.namespace
            },
            "spec": {
                "replicas": replicas,
                "selector": {
                    "matchLabels": {
                        "app": "work"
                    }
                },
                "template": {
                    "metadata": {
                        "labels": {
                            "app": "work"
                        }
                    },
                    "spec": {
                        "nodeSelector": {
                            "kubernetes.io/hostname": self.node.name
                        },
                        **_pause_spec(),
                    },
                },
            },
        }

    def wait_programmed(self) -> None:
        """Wait until the node has a KUBE-SVC chain for each Service with an endpoint (plus or minus 20),
        and the NAT table stops growing. Then record the size of the table."""
        t = self.t
        sizes: list[int] = []

        def programmed() -> bool:
            endpoints = sum(1 for e in t.k8s.list("v1", "Endpoints", all_namespaces=True)
                            if e.str("subsets", 0, "addresses", 0, "ip", default=""))
            state = self.rules()
            sizes.append(state["nat lines"])
            return state["KUBE-SVC chains"] >= endpoints - 20 and len(sizes) >= 3 and len(set(sizes[-3:])) == 1

        t.wait.until(programmed, timeout="30m", interval=20, what="kube-proxy has programmed the rules")
        state = self.rules()
        for name, value in state.items():
            t.metric(name.replace(" ", "_").replace("-", "_").lower() + "_before", value, node=self.node)
        version = self.node.run("iptables --version").stdout.strip()
        t.log(f"{self.node.name}: {version}; NAT table: {state}")
        if "legacy" not in version:
            t.log("NOTE: the node does not use iptables-legacy. Without full-table rewrites under the xtables"
                  " lock, v0.8.6 may not show the pile-up")

    def rules(self) -> dict[str, int]:
        cmd = ("iptables-save -t nat > /run/ktest-nat.txt; wc -l < /run/ktest-nat.txt;"
               " for c in KUBE-SVC CNI-DN CNI-SN; do grep -c \"^:$c-\" /run/ktest-nat.txt; done;"
               " rm -f /run/ktest-nat.txt")
        values = [int(v) for v in self.node.run(cmd, timeout=300).lines()]
        return dict(zip(("nat lines", "KUBE-SVC chains", "CNI-DN chains", "CNI-SN chains"), values))


def _pause_spec() -> JSON:
    return {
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


# One line each 0.1 s: uptime, iptables, ip6tables, portmap, iptables with a portmap parent, portmap
# with parent 1 (kubelet stopped the CNI call), age of the oldest portmap (s), multus.
PS_LOOP = r"""
stop=$1
end=$(( $(cut -d. -f1 /proc/uptime) + $2 ))
while [ ! -e "$stop" ] && [ "$(cut -d. -f1 /proc/uptime)" -lt "$end" ]; do
    ps -eo pid=,ppid=,etimes=,comm= | awk -v now="$(cut -d' ' -f1 /proc/uptime)" '
        {
            comm[$1] = $4
            parent[$1] = $2
            age[$1] = $3
        }
        END {
            for (p in comm) {
                c = comm[p]
                if (c == "portmap") {
                    portmap++
                    if (parent[p] == 1) {
                        orphaned++
                    }
                    if (age[p] > oldest) {
                        oldest = age[p]
                    }
                } else if (c ~ /^ip6tables/) {
                    ip6++
                } else if (c ~ /^iptables/) {
                    ip4++
                } else if (c == "multus") {
                    multus++
                }
                if (c ~ /^ip6?tables/ && comm[parent[p]] == "portmap") {
                    under++
                }
            }
            printf "%s %d %d %d %d %d %d %d\n", now, ip4, ip6, portmap, under, orphaned, oldest, multus
        }'
    sleep 0.1
done
"""
COLUMNS = ("t", "iptables", "ip6tables", "portmap", "iptables under portmap", "orphaned portmap", "oldest portmap",
           "multus")


class ProcessSampler:
    """Run `ps` on the node each 0.1 s in a background thread, until stop()."""

    def __init__(self, t: Test, node: Node, max_seconds: int = 3600) -> None:
        self.t, self.node = t, node
        self.stop_file = f"/run/ktest-ps-{t.run_id[-8:]}.stop"
        self.samples: list[dict[str, float]] = []
        self._done = threading.Event()
        cmd = f"sh -s {self.stop_file} {max_seconds}"
        t.background("ps every 0.1 s", lambda _: self._run(cmd, max_seconds))

    def _run(self, cmd: str, max_seconds: int) -> None:
        try:
            res = self.node.run(cmd, stdin=PS_LOOP, timeout=max_seconds + 120)
            for line in res.lines():
                self.samples.append(dict(zip(COLUMNS, (float(v) for v in line.split()))))
        finally:
            self._done.set()

    def stop(self) -> list[dict[str, float]]:
        self.node.run(f"touch {self.stop_file}", check=False)
        self._done.wait(300)
        self.node.run(f"rm -f {self.stop_file}", check=False)
        self.t.artifact("ps-samples.json", self.samples)
        return self.samples


def log_trend(t: Test, samples: list[dict[str, float]]) -> None:
    """The highest counts in each 5 s, so the log shows if the counts go up or down."""
    if not samples:
        return
    t.log("each 5 s, the highest count: iptables / ip6tables / portmap / iptables under portmap / orphaned")
    start = samples[0]["t"]
    buckets: dict[int, list[dict[str, float]]] = {}
    for s in samples:
        buckets.setdefault(int((s["t"] - start) // 5), []).append(s)
    for n, group in sorted(buckets.items()):
        peaks = [int(max(s[c] for s in group)) for c in COLUMNS[1:6]]
        t.log(f"  +{n * 5:4d}s  " + " / ".join(str(p) for p in peaks))


def check_pileup(t: Test, node: Node, obs: Observation, samples: list[dict[str, float]]) -> None:
    """The checks of all four tests: no pile-up of portmap or iptables processes, and no portmap call
    that is stopped by kubelet or does not end."""
    exec_summary = obs.summary("cni_exec", node)
    lock = obs.summary("xtables_lock", node)
    at_once = exec_summary.obj("max_concurrent_by_program").int("portmap", default=0)
    longest = exec_summary.obj("by_program", "portmap").float("max", default=0.0)
    by_parent = exec_summary.obj("by_parent")
    under_portmap = sum(by_parent.int(k) for k in by_parent if k.endswith("<-portmap"))
    calls = exec_summary.obj("by_cni_command")

    def peak(column: str) -> int:
        return int(max((s[column] for s in samples), default=0))

    log_trend(t, samples)
    t.metric("portmap_at_once", at_once, node=node)
    t.metric("portmap_longest_call", longest, unit="s", node=node)
    t.metric("iptables_commands_by_portmap", under_portmap, node=node)
    t.metric("xtables_lock_max_waiters", lock.float("max_waiters", default=0.0), node=node)
    t.metric("xtables_lock_waiting", lock.float("waiting_seconds", default=0.0), unit="s", node=node)
    t.log(f"CNI calls: {json.dumps(calls)}")
    t.log(f"processes by parent: {json.dumps(by_parent)}")
    holders = json.dumps(lock.obj("held_by_comm"))
    t.log(f"xtables lock: held by {holders}; most waiters {lock.float('max_waiters', default=0.0):.0f}")

    t.check(f"no more than {MAX_PORTMAP_AT_ONCE} portmap processes at once (exact, from exec events)",
            at_once <= MAX_PORTMAP_AT_ONCE,
            node=node,
            evidence={
                "at once": at_once,
                "calls": calls
            })
    t.check(f"each portmap call ends within {MAX_PORTMAP_CALL:.0f} s",
            longest <= MAX_PORTMAP_CALL,
            node=node,
            evidence={
                "longest": longest,
                "slowest processes": exec_summary.list("longest", default=[])
            })
    t.check(f"no more than {MAX_IPTABLES_AT_ONCE} iptables and ip6tables processes at once (ps each 0.1 s)",
            peak("iptables") + peak("ip6tables") <= MAX_IPTABLES_AT_ONCE,
            node=node,
            evidence={c: peak(c)
                      for c in COLUMNS[1:]})
    t.check("no portmap process without a parent (kubelet did not stop a CNI call at its limit)",
            peak("orphaned portmap") == 0,
            node=node,
            evidence={"most at once": peak("orphaned portmap")})
    last = samples[-1] if samples else {}
    t.check("no portmap process is left at the end",
            last.get("portmap", 0) == 0,
            node=node,
            evidence={
                "last sample": last,
                "samples": len(samples)
            })


def kubelet_errors(node: Node, journal: str) -> dict[str, int]:
    """Count the CNI errors of kubelet and containerd in the journal (`journal`: journalctl arguments)."""
    out: dict[str, int] = {}
    for unit, text in (("kubelet", "DeadlineExceeded"), ("kubelet", "failed to destroy network"),
                       ("containerd", "failed to destroy network")):
        cmd = f"journalctl -u {unit} {journal} --no-pager | grep -c {shlex.quote(text)}"
        value = node.run(cmd, check=False, timeout=120).stdout.strip()
        out[f"{unit}: {text}"] = int(value) if value.isdigit() else 0
    return out


def check_errors(t: Test, setup: Setup, journal: str, before: dict[str, int]) -> None:
    node = setup.node
    errors = kubelet_errors(node, journal)
    for name, count in errors.items():
        t.metric(name.replace(": ", "_").replace(" ", "_").lower(), count, node=node)
    t.check(f"kubelet stopped no CNI call at its {KUBELET_CNI_LIMIT:.0f} s limit (no DeadlineExceeded)",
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
    node = setup.node
    before = setup.rules()
    since = node.run("date '+%Y-%m-%d %H:%M:%S'").stdout.strip()
    with t.observe(node, *SAMPLERS) as obs:
        sampler = ProcessSampler(t, node)
        time.sleep(2)
        with t.step(f"stop the {setup.pods} work pods", node=node):
            started = time.monotonic()
            t.k8s.patch("apps/v1",
                        "Deployment",
                        "work", {"spec": {
                            "replicas": 0
                        }},
                        undo=False,
                        namespace=setup.namespace)
            gone_after = _watch_pods_go(t, setup, started)
            quiet = _wait_quiet(t, node)
        samples = sampler.stop()

    with t.step("check", node=node):
        times = sorted(gone_after.values())
        if times:
            t.metric("pods_terminating_median", statistics.median(times), unit="s", node=node)
            t.metric("pods_terminating_max", times[-1], unit="s", node=node)
        t.check(f"all {setup.pods} pods are gone within {KUBELET_CNI_LIMIT:.0f} s",
                len(times) == setup.pods and times[-1] <= KUBELET_CNI_LIMIT,
                node=node,
                evidence={
                    "gone": len(times),
                    "median": statistics.median(times) if times else None,
                    "max": times[-1] if times else None
                })
        _check_quiet(t, node, quiet)
        check_pileup(t, node, obs, samples)
        check_errors(t, setup, "--since " + shlex.quote(since), before)


def _wait_quiet(t: Test, node: Node) -> bool:
    """Wait until no portmap process has run for QUIET seconds (its iptables commands are its children).
    The pods can be gone before their portmap work is done: when kubelet stops a CNI call at its limit,
    portmap continues without a parent. False if the work does not end in QUIET_MAX."""
    cmd = "pgrep -cx portmap || true"
    quiet_since = [time.monotonic()]

    def quiet() -> bool:
        busy = int(node.run(cmd, check=False, timeout=30).stdout.strip() or "1")
        if busy:
            quiet_since[0] = time.monotonic()
        return time.monotonic() - quiet_since[0] >= QUIET

    return t.wait.until(quiet, timeout=QUIET_MAX, interval=1, what="portmap is quiet", on_timeout="return") is not None


def _check_quiet(t: Test, node: Node, quiet: bool) -> None:
    t.check(f"the portmap work ends: no portmap process for {QUIET} s within {QUIET_MAX} after the pods are done",
            quiet,
            node=node)


def _watch_pods_go(t: Test, setup: Setup, started: float) -> dict[str, float]:
    """Poll each 2 s until no work pod is left (10 min at most). Return the seconds until each pod was gone."""
    gone: dict[str, float] = {}
    present = {p.name for p in t.k8s.pods(setup.namespace, selector="app=work")}
    end = started + 600
    while present and time.monotonic() < end:
        time.sleep(2)
        now = {p.name for p in t.k8s.pods(setup.namespace, selector="app=work")}
        for name in present - now:
            gone[name] = round(time.monotonic() - started, 1)
        present = now
    t.log(f"{len(gone)} pods gone; {len(present)} left")
    return gone


def reboot_test(t: Test, version: Version) -> None:
    """Reboot the node with the work pods on it. Look for the pile-up while the pods start again: the
    exec and lock samplers record from early in the boot (before containerd), and ps runs each 0.1 s
    from when SSH answers."""
    setup = Setup(t, version)
    setup.run()
    node = setup.node
    before = setup.rules()
    command = setup.settings.str("reboot_command")
    method: reboot.RebootMethod = reboot.Command(command) if command else reboot.Ssh()
    with t.observe(node, *SAMPLERS) as obs:
        with t.step("reboot the node", node=node):
            boot = node.reboot(via=method, timeout="20m")
            returned = time.monotonic()
            sampler = ProcessSampler(t, node)
        with t.step("the pods run again", node=node):
            t.wait.node_ready(node, boot_id=boot.new_boot_id, timeout="15m")
            again = t.wait.until(lambda: _all_run(t, setup),
                                 timeout="15m",
                                 interval=5,
                                 what=f"{setup.pods} work pods run again",
                                 on_timeout="return")
            after = time.monotonic() - returned if again else None
            quiet = _wait_quiet(t, node)
        samples = sampler.stop()

    with t.step("check", node=node):
        if after is not None:
            t.metric("work_pods_run_after_reboot", after, unit="s", node=node)
        not_running = {p.name: p.state for p in t.k8s.pods(node=node) if not p.running}
        t.check("all work pods run again within 15 min of the reboot",
                after is not None,
                node=node,
                evidence={
                    "after": after,
                    "not running": not_running
                })
        _check_quiet(t, node, quiet)
        check_pileup(t, node, obs, samples)
        check_errors(t, setup, "-b", before)


def _all_run(t: Test, setup: Setup) -> bool:
    return len(t.k8s.running_pods(setup.namespace, selector="app=work", node=setup.node)) == setup.pods
