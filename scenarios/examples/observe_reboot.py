"""Do the node samplers record each boot, also a reboot that the test does not start itself?

Start the samplers. Reboot the node two times: one reboot with node.reboot(), and one reboot that
ktest-api does not know about (as from a play or a crash).
Then read the metrics of each boot. The samplers give one segment for each boot. The segments of
the new boots start early in the boot, before containerd and kubelet.

The test checks that the other nodes are Ready before each reboot. ktest has no reboot guard.

The param `reboot_command` is a command on this machine that reboots the node, for example through
a power controller. It gets KTEST_NODE and KTEST_BOOT_ID. The first reboot gives it to node.reboot()
as the start. The second reboot runs it without node.reboot(), so ktest-api does not see a reboot.
Empty: systemctl reboot through SSH.
"""

from ktest_api import Json, Node
from ktest import Test, param, scenario

PARAMS = {
    "node": param(str, doc="the node to reboot"),
    "reboot_command": param(str, "", doc="a command on this machine that reboots the node; empty: SSH"),
}
SAMPLERS = ("pressure", "xtables_lock", "kube_proxy")


def others_not_ready(t: Test, node: Node) -> list[str]:
    """The names of the other nodes that are not Ready."""
    down = []
    for other in t.nodes.others(node):
        obj = other.k8s_object() or Json()
        ready = [c for c in obj.objs("status", "conditions") if c.str("type") == "Ready"]
        if not ready or ready[0].str("status") != "True":
            down.append(other.name)
    return down


def run_command(t: Test, node: Node, command: str) -> None:
    """Run the reboot command on this machine, with KTEST_NODE and KTEST_BOOT_ID."""
    t.shell(command, timeout="30m", env={"KTEST_NODE": node.name, "KTEST_BOOT_ID": node.boot_id()})


def settle(t: Test, node: Node) -> None:
    """Idempotent: wait until the node is Ready and its pods are settled."""
    t.wait.node_ready(node, timeout="20m")
    t.wait.pods_settled(node, timeout="10m")


@scenario(params=PARAMS)
def observe_reboot(t: Test, node: str, reboot_command: str) -> None:
    target = t.node(node)
    with t.step("the node is ready", node=target):
        settle(t, target)  # an earlier run that stopped can leave the node in a reboot
    boots = [target.boot_id()]

    # The samplers run in each boot until the block ends. The observer starts a boot unit and writes
    # to /var/lib/ktest/observe_reboot/ on the node. The reboots need not tell the observer.
    with t.observe(target, *SAMPLERS, max_duration="45m") as obs:
        with t.step("reboot with node.reboot()", node=target):
            down = others_not_ready(t, target)
            if not t.check("the other nodes are Ready before the reboot", not down, evidence={"down": down}):
                return
            boot = target.reboot(via=(lambda: run_command(t, target, reboot_command)) if reboot_command else None)
            boots.append(boot.new_boot_id)
            t.check(
                "the node is Ready after the reboot", t.wait.node_ready(target, boot_id=boot.new_boot_id, timeout="15m")
            )

        with t.step("reboot that ktest-api does not start", node=target):
            down = others_not_ready(t, target)
            if not t.check("the other nodes are Ready before the reboot", not down, evidence={"down": down}):
                return
            if reboot_command:
                run_command(t, target, reboot_command)
            else:
                target.run("systemd-run --quiet --on-active=2 systemctl reboot", sudo=True)
            t.wait.new_boot(target, boots[-1], timeout="20m")  # the API reports the new boot ID
            t.check("the node is Ready after the reboot", t.wait.node_ready(target, timeout="15m"))
            boots.append(target.boot_id())

    # obs.stop() at the end of the block pulled the directory of each boot. Each boot is one segment.
    segments = obs.segments.get(target.name, [])
    t.check(
        "there is one segment for each boot",
        [s.boot_id for s in segments] == boots,
        evidence={"boots": boots, "segments": [s.boot_id for s in segments]},
    )
    for seg in segments[1:]:
        t.check(f"boot {seg.seq} is sampled from early in the boot", seg.from_boot, severity="warn", node=target)
    for seg in segments:
        pressure = seg.summaries.get("pressure") or Json()
        lock = seg.summaries.get("xtables_lock") or Json()
        t.check(f"boot {seg.seq} has pressure records", pressure.int("records", default=0) > 0, node=target)
        t.metric("xtables_lock_held_seconds", lock.float("held_seconds", default=0.0), unit="s", node=target)
        t.log(
            f"boot {seg.seq} ({seg.boot_id[:8]}): {seg.stopped - seg.started:.0f}s sampled, "
            f"{pressure.int('records', default=0)} pressure records, errors={sorted(seg.errors)}"
        )

    # The reboots change no configuration. The cleanup waits until the node and its pods are back.
    with t.step("cleanup", node=target):
        settle(t, target)
