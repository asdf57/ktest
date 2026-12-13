"""The two test flows: stop the pods (delete test) or reboot the node (reboot test)."""

import statistics
import time

from ktest_api import Json, Node
from ktest import Test

from .checks import KUBELET_CNI_LIMIT
from .observe import watch
from .testbed import Testbed
from .versions import Version

CNI_HOLD = 120  # seconds after the new boot until the reboot test lets the CNI start


def delete_test(t: Test, version: Version) -> None:
    """Stop all work pods at the same time (scale to 0). Look for the pile-up while the pods stop."""
    testbed = Testbed(t, version)
    with t.step("clean up leftovers", node=testbed.node):
        testbed.clean()
    try:
        testbed.prepare()
        _delete(t, testbed)
    finally:
        with t.step("cleanup", node=testbed.node):
            testbed.clean()


def _delete(t: Test, testbed: Testbed) -> None:
    watch(t, testbed, lambda: _stop_pods(t, testbed))


def _stop_pods(t: Test, testbed: Testbed) -> None:
    """Scale the work pods to 0, and check that they are gone within the kubelet CNI limit."""
    with t.step(f"stop the {testbed.pods} work pods", node=testbed.node):
        started = time.monotonic()
        t.k8s.scale("Deployment", "work", testbed.namespace, 0)
        gone = _watch_pods_go(t, testbed, started)
    times = sorted(gone.values())
    if times:
        t.metric("pods_terminating_median", statistics.median(times), unit="s", node=testbed.node)
        t.metric("pods_terminating_max", times[-1], unit="s", node=testbed.node)
    t.check(f"all {testbed.pods} pods are gone within {KUBELET_CNI_LIMIT:.0f}s",
            len(times) == testbed.pods and times[-1] <= KUBELET_CNI_LIMIT,
            node=testbed.node,
            evidence={
                "gone": len(times),
                "median": statistics.median(times) if times else None,
                "max": times[-1] if times else None
            })


def _watch_pods_go(t: Test, testbed: Testbed, started: float) -> dict[str, float]:
    """Poll each 2 s until no work pod is left (maximum 10 min). Return, for each pod, the seconds
    until the pod is gone."""
    gone: dict[str, float] = {}
    present = {p.name for p in t.k8s.pods(testbed.namespace, selector="app=work")}
    t.wait.until(lambda: _all_gone(t, testbed, started, present, gone),
                 timeout="10m",
                 interval=2,
                 what="the work pods are gone",
                 on_timeout="return",
                 status=lambda: f"{len(present)} left")
    t.log(f"{len(gone)} pods are gone. {len(present)} are left.")
    return gone


def _all_gone(t: Test, testbed: Testbed, started: float, present: set[str], gone: dict[str, float]) -> bool:
    """Record in `gone` the pods that left `present` since the last call. Return True if no pod is left."""
    now = {p.name for p in t.k8s.pods(testbed.namespace, selector="app=work")}
    for name in present - now:
        gone[name] = round(time.monotonic() - started, 1)
    present.intersection_update(now)
    return not present


def reboot_test(t: Test, version: Version, reboot_command: str, cni_hold_label: str) -> None:
    """Reboot the node that has the work pods. Look for the pile-up while the pods start again. The
    samplers record from early in the boot, before containerd starts."""
    testbed = Testbed(t, version)
    with t.step("clean up leftovers", node=testbed.node):
        testbed.clean(cni_hold_label)
    try:
        testbed.prepare()
        _reboot(t, testbed, reboot_command, cni_hold_label)
    finally:
        with t.step("cleanup", node=testbed.node):
            testbed.clean(cni_hold_label)


def others_not_ready(t: Test, node: Node) -> list[str]:
    """The names of the other nodes that are not Ready."""
    down = []
    for other in t.nodes.others(node):
        ready = [c for c in (other.k8s_object() or Json()).objs("status", "conditions") if c.str("type") == "Ready"]
        if not ready or ready[0].str("status") != "True":
            down.append(other.name)
    return down


def _reboot(t: Test, testbed: Testbed, reboot_command: str, cni_hold_label: str) -> None:
    watch(t, testbed, lambda: _reboot_node(t, testbed, reboot_command, cni_hold_label), whole_boot=True)


def _start_reboot(t: Test, node: Node, reboot_command: str) -> None:
    """Run the reboot command on this machine, with KTEST_NODE and KTEST_BOOT_ID."""
    t.shell(reboot_command, timeout="30m", env={"KTEST_NODE": node.name, "KTEST_BOOT_ID": node.boot_id()})


def _reboot_node(t: Test, testbed: Testbed, reboot_command: str, cni_hold_label: str) -> None:
    """Reboot the node (hold the CNI if a label is given), and check that the work pods run again."""
    node = testbed.node
    down = others_not_ready(t, node)
    if not t.check("the other nodes are Ready before the reboot", not down, node=node, evidence={"down": down}):
        return
    if cni_hold_label:
        hold(t, node, cni_hold_label, CNI_HOLD)
    with t.step("reboot the node", node=node):
        start = (lambda: _start_reboot(t, node, reboot_command)) if reboot_command else None
        boot = node.reboot(via=start, timeout="20m")
        returned = time.monotonic()
    with t.step("the pods run again", node=node):
        t.wait.node_ready(node, boot_id=boot.new_boot_id, timeout="15m")
        again = t.wait.until(lambda: testbed.running() == testbed.pods,
                             timeout="15m",
                             what=f"{testbed.pods} work pods run again",
                             on_timeout="return",
                             status=lambda: f"{testbed.running()} run")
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


def hold(t: Test, node: Node, label: str, delay: int) -> None:
    """Remove the label now. Set it again `delay` seconds after the new boot. If the test stops first,
    the cleanup sets the label again."""
    key = label.partition("=")[0]
    t.k8s.label("v1", "Node", node.name, {key: None})
    t.after_new_boot("release-the-cni", node, lambda: _release(t, node, label), delay=delay)
    t.log(f"{node.name}: the label {label} is removed until {delay}s after the new boot")


def _release(t: Test, node: Node, label: str) -> None:
    """Set the label "key=value" on the node again."""
    key, _, value = label.partition("=")
    t.k8s.label("v1", "Node", node.name, {key: value})
    t.log(f"{node.name}: the label {label} is set again. The CNI can start.")
