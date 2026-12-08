"""Tour: the basics of poking at a node. Files and sysctls, systemd units, the node's own API
object and inventory vars, running one thing on every node at once, and a change that undoes
itself.

    python3 demos/tour_node.py
"""

from lab import NODE, config

from ktest import Json, KtestClient

with KtestClient(config()) as api:
    node = api.node(NODE)

    # Files (sysctls are files under /proc/sys).
    print("ip_forward:", (node.file("/proc/sys/net/ipv4/ip_forward") or "?").strip())
    print("bridge-nf-call-iptables:", (node.file("/proc/sys/net/bridge/bridge-nf-call-iptables")
                                       or "module not loaded").strip())
    print("CNI configs:", node.run("ls /etc/cni/net.d", check=False).lines())
    print("has /etc/containerd/config.toml:", node.has_file("/etc/containerd/config.toml"))

    # A command's result: rc, stdout, stderr, ok; check=True raises CommandFailed instead.
    res = node.run("systemctl is-active kubelet containerd", check=False)
    print("units:", res.lines(), "rc", res.rc)

    # The node as the API has it, and as the inventory has it.
    obj = node.k8s_object() or Json()
    print("kubelet", obj.str("status", "nodeInfo", "kubeletVersion", default="?"), "| taints",
          [t.str("key") for t in obj.objs("spec", "taints")], "| groups", node.groups, "| ansible_host",
          node.hostvars.get("ansible_host"))

    # Every node at once, one thread each, results in node order.
    kernels = api.nodes.run(lambda n: n.run("uname -r", check=False).stdout.strip())
    print("kernels:", dict(zip([n.name for n in api.nodes], kernels)))

    # A change with its undo: put back when the client closes (or now, with .handle.undo()).
    node.run("touch /run/ktest-tour", undo="rm -f /run/ktest-tour")
    print("marker while open:", node.has_file("/run/ktest-tour"))

with KtestClient(config()) as api:
    print("marker after close:", api.node(NODE).has_file("/run/ktest-tour"))
