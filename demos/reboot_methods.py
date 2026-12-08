"""Reboot methods: how node.reboot(via=...) starts a reboot.

A reboot method is a subclass of RebootMethod. It implements start(node). start() returns when the
reboot is started. It raises an exception if the reboot did not start. ktest.reboot has these:
    reboot.Ssh()               systemctl reboot over SSH (the default)
    reboot.Command(cmd)        a command on this machine (KTEST_NODE, KTEST_NODE_ADDRESS and
                               KTEST_BOOT_ID are set)
    reboot.IpmiPowerCycle()    stub
    reboot.IloColdBoot()       stub

This demo does not reboot the node. It shows a custom reboot method, and what occurs when a reboot
method fails: ktest records the failure, and the node stays in its boot.

    python3 demos/reboot_methods.py
"""

from typing import override

from lab import NODE, config

from ktest import KtestClient, Node, RebootMethod, reboot, shell


class DryRun(RebootMethod):
    """A custom reboot method. It writes what a real method would do, and then fails, so that the
    node does not reboot."""

    @override
    def start(self, node: Node) -> None:
        shell(f"echo would power-cycle {node.name} at {node.address}")
        raise RuntimeError("dry run: the reboot did not start")


with KtestClient(config(), yes=True) as api:
    target = api.node(NODE)
    before = target.boot_id()

    for method in (DryRun(), reboot.IloColdBoot()):
        try:
            target.reboot(via=method)
        except (RuntimeError, NotImplementedError) as e:
            print(f"{method.name}: {type(e).__name__}: {e}")

    print(f"{target.name}: the boot ID did not change: {target.boot_id() == before}")
