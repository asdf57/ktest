"""The test bed: the target node, its portmap version and the load on the cluster."""

import json
import shlex

from ktest_api import JSON, Json, Node
from ktest import Test

from .manifests import not_on, pause_set, service
from .versions import Version, portmap_binary

CNI_BIN_DIR = "/opt/cni/bin"
CNI_CONF_DIR = "/etc/cni/net.d"
NAMESPACE = "ktest-portmap"  # the Services and the pods of the tests

# The load.
SERVICES = 25000  # the number of Services in the cluster after the setup
BACKENDS = 8  # the number of endpoint pods for the Services (on the other nodes)
PODS = 100  # the number of work pods on the target node (fewer if the node has no room)
MIN_PODS = 30  # the lab showed the pile-up with 30 pods


class Testbed:
    """The target node, its portmap version and the load."""

    def __init__(self, t: Test, version: Version) -> None:
        self.t = t
        self.version = version
        self.node: Node = t.nodes.group("workers")[0]
        self.namespace = NAMESPACE
        self.pods = 0

    def clean(self, cni_hold_label: str = "") -> None:
        """Idempotent: set the known good state. Restore the original portmap, set the CNI label
        again, and delete the namespace with the Services and the pods. It needs no data from an
        earlier run."""
        t, node = self.t, self.node
        node.restore_file(CNI_BIN_DIR + "/portmap")
        if cni_hold_label:
            key, _, value = cni_hold_label.partition("=")
            t.k8s.label("v1", "Node", node.name, {key: value})
        t.k8s.delete("v1", "Namespace", self.namespace, wait="30m")

    def prepare(self) -> None:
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
        """Make sure that the node is ready and that no CNI work is in progress. Otherwise, a slow
        result can have a cause other than portmap."""
        t, node = self.t, self.node
        t.wait.node_ready(node, timeout="5m")
        t.wait.pods_settled(node, timeout="10m")
        t.wait.until(
            lambda: not node.processes(r"^(portmap|ip6?tables)$"),
            timeout="5m",
            interval=2,
            what="no portmap or iptables process runs on the node",
        )

    def install_portmap(self) -> None:
        """Install the portmap of the test version. clean() installs the original portmap again."""
        node = self.node
        if node.run("uname -m").stdout.strip() != "x86_64":
            raise RuntimeError(f"{node.name} is not x86_64; the tests use the amd64 release")
        conf_dir = shlex.quote(CNI_CONF_DIR)
        first = node.run(f"ls {conf_dir}/*.conf {conf_dir}/*.conflist 2>/dev/null | sort | head -n 1").stdout.strip()
        wanted = json.loads(node.file(first) or "{}").get("cniVersion", "")
        if wanted not in self.version.cni_versions:
            raise RuntimeError(
                f"{first} has cniVersion {wanted!r}; portmap {self.version.tag} supports"
                f" {', '.join(self.version.cni_versions)}"
            )
        node.replace_file(CNI_BIN_DIR + "/portmap", portmap_binary(self.version), mode="0755")
        self.t.log(f"{node.name}: portmap {self.version.tag} is installed ({first}: cniVersion {wanted})")

    def add_services(self) -> None:
        """Add Services with one port until the cluster has the specified number. Each Service selects
        one backend pod. As a result, kube-proxy writes the rules for one endpoint for each Service.
        clean() deletes the namespace. This also deletes the Services and the pods."""
        t = self.t
        t.k8s.namespace(self.namespace)
        have = len(t.k8s.list("v1", "Service", all_namespaces=True))
        add = max(0, SERVICES - have)
        t.log(f"the cluster has {have} Services. The test adds {add}.")
        if not add:
            return
        backends = BACKENDS
        # Pause pods on the other nodes, also on control-plane nodes. The Services select them by pod name.
        spec: JSON = {
            "affinity": not_on(self.node.name),
            "tolerations": [
                {"key": key, "operator": "Exists", "effect": "NoSchedule"}
                for key in ("node-role.kubernetes.io/master", "node-role.kubernetes.io/control-plane")
            ],
        }
        t.k8s.apply(pause_set("StatefulSet", "backend", self.namespace, backends, spec))
        t.wait.until(
            lambda: len(t.k8s.running_pods(self.namespace, selector="app=backend")) == backends,
            timeout="10m",
            what=f"{backends} backend pods run",
        )
        for first in t.progress(range(0, add, 1000), what=f"add {add} Services in batches of 1000"):
            t.k8s.apply([service(i, self.namespace, backends) for i in range(first, min(first + 1000, add))])

    def start_pods(self) -> None:
        """Start the work pods on the target node. The number is PODS, or fewer if the node has no
        room for PODS pods."""
        t, node = self.t, self.node
        allocatable = int((node.k8s_object() or Json()).str("status", "allocatable", "pods"))
        room = allocatable - len(t.k8s.pods(node=node)) - 2
        self.pods = min(PODS, room)
        if self.pods < MIN_PODS:
            raise RuntimeError(
                f"{node.name} has room for {room} pods ({allocatable} allocatable); the test needs"
                f" {MIN_PODS} or more. Remove pods from the node, then run the test again"
            )
        spec: JSON = {"nodeSelector": {"kubernetes.io/hostname": node.name}}
        t.k8s.apply(pause_set("Deployment", "work", self.namespace, self.pods, spec))
        t.wait.until(
            lambda: self.running() == self.pods,
            timeout="15m",
            what=f"{self.pods} work pods run on {node.name}",
            status=lambda: f"{self.running()} run",
        )
        t.log(f"{self.pods} work pods run on {node.name}")

    def running(self) -> int:
        return len(self.t.k8s.running_pods(self.namespace, selector="app=work", node=self.node))

    def wait_programmed(self) -> None:
        """Wait until the node has a KUBE-SVC chain for each Service that has an endpoint (tolerance: 20
        chains), and until the NAT table stops growing. Then record the size of the table."""
        t = self.t
        sizes: list[dict[str, int]] = []
        t.wait.until(
            lambda: self._programmed(sizes),
            timeout="30m",
            interval=20,
            what="kube-proxy has programmed the rules",
            status=lambda: sizes[-1] if sizes else None,
        )
        for name, value in sizes[-1].items():
            t.metric(name.replace(" ", "_").replace("-", "_").lower() + "_before", value, node=self.node)
        version = self.node.run("iptables --version").stdout.strip()
        t.log(f"{self.node.name}: {version}; NAT table: {sizes[-1]}")
        if "legacy" not in version:
            t.log(
                "NOTE: the node does not use iptables-legacy. Without full-table writes under the xtables"
                " lock, v0.8.6 can pass"
            )

    def _programmed(self, sizes: list[dict[str, int]]) -> bool:
        """Append the rule counts to `sizes`. Return True if the KUBE-SVC chains cover the endpoints and
        the NAT table did not change in the last three counts."""
        endpoints = sum(
            1
            for e in self.t.k8s.list("v1", "Endpoints", all_namespaces=True)
            if e.str("subsets", 0, "addresses", 0, "ip", default="")
        )
        sizes.append(self.rules())
        last = [s["nat lines"] for s in sizes[-3:]]
        return sizes[-1]["KUBE-SVC chains"] >= endpoints - 20 and len(last) == 3 and len(set(last)) == 1

    def rules(self) -> dict[str, int]:
        """The number of lines in the NAT table, and the number of KUBE-SVC, CNI-DN and CNI-SN chains."""
        cmd = (
            "iptables-save -t nat > /run/ktest-nat.txt; wc -l < /run/ktest-nat.txt;"
            ' for c in KUBE-SVC CNI-DN CNI-SN; do grep -c "^:$c-" /run/ktest-nat.txt; done;'
            " rm -f /run/ktest-nat.txt"
        )
        values = [int(v) for v in self.node.run(cmd, timeout=300, sudo=True).lines()]
        return dict(zip(("nat lines", "KUBE-SVC chains", "CNI-DN chains", "CNI-SN chains"), values))
