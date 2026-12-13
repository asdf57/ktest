"""SKETCH of the target design (not runnable today). See design/examples/README.md.

Do the node samplers record each boot, also a reboot that the test does not start itself?

Start the samplers. Reboot the node two times: one cold boot through OSB, and one reboot from an
Ansible play (the play reboots the node itself). Then read the metrics of each boot.
"""

import time

from ktest_api import Json, Node
from ktest_api.ext.osb import OsbColdBoot

from ktest import Test, param, scenario

PARAMS = {"node": param(str, doc="the node to reboot")}
SAMPLERS = ("pressure", "xtables_lock", "kube_proxy")


def others_ready(t: Test, node: Node) -> list[str]:
    """The test writer's own guard: the names of the other nodes that are not Ready."""
    down = []
    for other in t.nodes.others(node):
        obj = other.k8s_object() or Json()
        ready = [c for c in obj.objs("status", "conditions", default=[]) if c.str("type") == "Ready"]
        if not ready or ready[0].str("status") != "True":
            down.append(other.name)
    return down


def settle(t: Test, node: Node) -> None:
    """Idempotent: wait until the node is Ready and its pods are settled."""
    t.wait.node_ready(node, timeout="20m")
    t.wait.pods_settled(node, timeout="10m")


@scenario(params=PARAMS)
def observe_reboot(t: Test, node: str) -> None:
    target = t.node(node)
    with t.step("the node is ready", node=target):
        settle(t, target)  # the start state: a node that an earlier run rebooted is back
    boots = [target.boot_id()]

    # NEW: the samplers run in each boot until the block ends. The observer enables a boot unit and
    # writes to /var/lib/ktest/observe_reboot/<boot id>/ on the node (a fixed name from the test).
    # No reboot needs to tell the observer. The observer removes leftovers of that directory at its
    # start, and removes the directory and the unit at the end of the block.
    with t.observe(target, *SAMPLERS, max_duration="45m") as obs:
        time.sleep(5)

        with t.step("cold boot through OSB", node=target):
            down = others_ready(t, target)  # NEW: no guard in the platform. The test checks.
            if not t.check("the other nodes are Ready before the reboot", not down, evidence={"down": down}):
                return
            boot = target.reboot(via=OsbColdBoot())  # one action: start the method, wait for a new boot ID
            boots.append(boot.new_boot_id)
            t.check("the node is Ready after the cold boot",
                    t.wait.node_ready(target, boot_id=boot.new_boot_id, timeout="15m"))

        with t.step("reboot from an Ansible play", node=target):
            # The play updates the kernel and reboots the node (ansible.builtin.reboot). ktest-api
            # does not know that a reboot occurs. The observation continues anyway.
            t.ansible.play("playbooks/kernel_update.yml", limit=target)
            t.wait.new_boot(target, old_boot_id=boots[-1], timeout="20m")
            boots.append(target.boot_id())
            t.check("the node is Ready after the play", t.wait.node_ready(target, boot_id=boots[-1], timeout="15m"))

        time.sleep(10)

    # obs.stop() at the end of the block pulled each boot directory. Each boot is one segment.
    segments = obs.segments[node]
    t.check("there is one segment for each boot", [s.boot_id for s in segments] == boots,
            evidence={
                "boots": boots,
                "segments": [s.boot_id for s in segments]
            })
    for seg in segments[1:]:
        t.check(f"boot {seg.seq} is sampled from early in the boot", seg.from_boot, severity="warn", node=target)

    for seg in segments:
        lock = seg.summaries.get("xtables_lock") or Json()
        pressure = seg.summaries.get("pressure") or Json()
        t.metric("xtables_lock_held_seconds", lock.float("held_seconds", default=0.0), unit="s", node=target)
        t.metric("xtables_lock_max_waiters", lock.float("max_waiters", default=0.0), node=target)
        t.log(f"boot {seg.seq} ({seg.boot_id[:8]}): {seg.stopped - seg.started:.0f}s sampled, "
              f"{pressure.int('records', default=0)} pressure records, errors={sorted(seg.errors)}")

    # The reboots change no configuration. The cleanup leaves the node Ready, with its pods settled:
    # the reboots also restart the pods of the node. The writer knows it.
    with t.step("cleanup", node=target):
        settle(t, target)
