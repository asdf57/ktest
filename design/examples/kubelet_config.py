"""SKETCH of the target design (not runnable today). See design/examples/README.md.

Does the kubelet start again with a changed config file, and does a node sysctl change apply?

Replace the kubelet config file of a node with a version that sets maxPods to 50, restart the
kubelet, and check the capacity in the API. Set a sysctl, and check its value. Restore both in the
body. The cleanup makes sure of the known good state, also after a crash.
"""

from ktest_api import Node

from ktest import Test, param, scenario

CONFIG = "/var/lib/kubelet/config.yaml"
SYSCTL = "net.ipv4.tcp_keepalive_time"
SYSCTL_GOOD = 7200  # the value of the site: the test writer knows it
PARAMS = {"node": param(str, doc="the node to change")}


def max_pods(node: Node) -> int:
    obj = node.k8s_object()
    return int(obj.str("status", "capacity", "pods")) if obj else 0


def clean(t: Test, node: Node) -> None:
    """Idempotent. It needs no data from a run:
    - restore_file moves the original back only if a copy from replace_file is there;
    - the sysctl gets the known good value of the site;
    - the kubelet restarts, and the node must be Ready again (the "Y" of a config change)."""
    node.restore_file(CONFIG)  # NEW
    node.run(f"sysctl -w {SYSCTL}={SYSCTL_GOOD}", sudo=True)
    node.run("systemctl restart kubelet", sudo=True)
    t.wait.node_ready(node, timeout="3m")


@scenario(params=PARAMS)
def kubelet_config(t: Test, node: str) -> None:
    target = t.node(node)
    with t.step("clean up leftovers", node=target):
        clean(t, target)

    with t.step("change the kubelet config", node=target):
        original = target.file(CONFIG)
        if not t.check("the kubelet config exists", original is not None, node=target):
            return
        assert original is not None
        changed = target.replace_file(CONFIG, original.replace("maxPods: 110", "maxPods: 50").encode())
        target.run("systemctl restart kubelet", sudo=True)
        t.wait.node_ready(target, timeout="3m")
        t.check("the API reports 50 pods of capacity", t.wait.until(lambda: max_pods(target) == 50, timeout="2m"))

    with t.step("restore the kubelet config", node=target):
        changed.undo()  # NEW: moves the original back now. Nothing calls it later.
        target.run("systemctl restart kubelet", sudo=True)
        t.check("the API reports 110 pods of capacity", t.wait.until(lambda: max_pods(target) == 110, timeout="3m"))

    with t.step("change a sysctl", node=target):
        target.run(f"sysctl -w {SYSCTL}=600", sudo=True)
        value = target.run(f"sysctl -n {SYSCTL}").stdout.strip()
        t.check("the sysctl has the new value", value == "600", node=target, evidence={"value": value})

    with t.step("cleanup", node=target):  # no finally: if the body stops, the next run cleans up
        clean(t, target)
