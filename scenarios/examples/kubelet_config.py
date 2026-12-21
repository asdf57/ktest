"""Does the kubelet start again with a changed config file, and does a node sysctl change apply?

Replace the kubelet config file of a node with a version that sets maxPods to 50, restart the
kubelet, and check the capacity in the API. Restore the file in the body, and check the capacity
again. Set a sysctl, and check its value. The cleanup sets the known good state at the start and
at the end: the original config file, the good sysctl value, and a Ready node.
"""

import re

from ktest_api import Node

from ktest import Test, param, scenario

CONFIG = "/var/lib/kubelet/config.yaml"
MAX_PODS = 50
SYSCTL = "net.ipv4.tcp_keepalive_time"
SYSCTL_GOOD = 7200  # the value of the site (the kernel default)
PARAMS = {"node": param(str, doc="the node to change")}


def max_pods(t: Test, node: Node) -> int:
    """The pod capacity of the node in the API, or 0 if the node does not show it (yet)."""
    status = t.k8s.node(node)
    return int(status.capacity.get("pods", 0)) if status is not None else 0


def with_max_pods(config: str, count: int) -> str:
    """Returns the kubelet config with maxPods set to count."""
    if re.search(r"(?m)^maxPods:", config):
        return re.sub(r"(?m)^maxPods:.*$", f"maxPods: {count}", config)
    return config.rstrip("\n") + f"\nmaxPods: {count}\n"


def clean(t: Test, node: Node) -> None:
    """Idempotent. It needs no data from an earlier run: restore_file moves the original back only if
    a copy from replace_file is there (ignore_not_found=True), and the sysctl gets the known good value."""
    node.restore_file(CONFIG, ignore_not_found=True)
    node.run(f"sysctl -w {SYSCTL}={SYSCTL_GOOD}", sudo=True)
    node.run("systemctl restart kubelet", sudo=True)
    t.wait.node_ready(node, timeout="3m")


@scenario(params=PARAMS)
def kubelet_config(t: Test, node: str) -> None:
    target = t.node(node)
    with t.step("clean up leftovers", node=target):
        clean(t, target)
    before = max_pods(t, target)

    with t.step("change the kubelet config", node=target):
        original = target.file(CONFIG, sudo=True)
        if not t.check("the kubelet config exists", original is not None, node=target):
            return
        assert original is not None
        changed = target.replace_file(CONFIG, with_max_pods(original.text, MAX_PODS).encode())
        target.run("systemctl restart kubelet", sudo=True)
        t.wait.node_ready(target, timeout="3m")
        t.check(
            f"the API reports {MAX_PODS} pods of capacity",
            t.wait.until(lambda: max_pods(t, target) == MAX_PODS, timeout="2m", check=False),
            node=target,
            evidence={"pods": max_pods(t, target)},
        )

    with t.step("restore the kubelet config", node=target):
        changed.undo()
        target.run("systemctl restart kubelet", sudo=True)
        t.check(
            f"the API reports {before} pods of capacity again",
            t.wait.until(lambda: max_pods(t, target) == before, timeout="3m", check=False),
            node=target,
            evidence={"pods": max_pods(t, target)},
        )

    with t.step("change a sysctl", node=target):
        target.run(f"sysctl -w {SYSCTL}=600", sudo=True)
        value = target.run(f"sysctl -n {SYSCTL}").stdout.strip()
        t.check("the sysctl has the new value", value == "600", node=target, evidence={"value": value})

    with t.step("cleanup", node=target):  # no finally: if the body stops, the next run cleans up at its start
        clean(t, target)
