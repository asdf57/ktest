"""Reboot methods for node.reboot(via=...).

node.reboot() has three steps: ktest reads the boot ID, the reboot method starts the reboot, and
ktest waits for a new boot ID. A reboot method is a subclass of RebootMethod. It implements one
method, start(node). start() returns when the reboot is started. It raises an exception if the
reboot did not start.

    class PowerCycle(RebootMethod):
        def start(self, node: Node) -> None:
            shell(f"./bmc-cycle.sh {node.address}")

    node.reboot(via=PowerCycle())

Put a reboot method for one site in ktest/ext/, or next to the tests that use it.
"""

from typing import override

from ._api import Duration, Node, RebootMethod, Ssh, shell


class Command(RebootMethod):
    """A command on this machine starts the reboot: sh -c cmd in the site file's directory, with
    KTEST_NODE, KTEST_NODE_ADDRESS and KTEST_BOOT_ID set. Exit code 0: the reboot is started."""

    def __init__(self, cmd: str, timeout: Duration = "30m") -> None:
        self.cmd = cmd
        self.timeout = timeout

    @property
    @override
    def name(self) -> str:
        return f"Command({self.cmd})"

    @override
    def start(self, node: Node) -> None:
        env = {"KTEST_NODE": node.name, "KTEST_NODE_ADDRESS": node.address, "KTEST_BOOT_ID": node.boot_id()}
        shell(self.cmd, timeout=self.timeout, env=env)


class IpmiPowerCycle(RebootMethod):
    """Stub: a cold boot through the node's BMC (ipmitool chassis power cycle)."""

    @override
    def start(self, node: Node) -> None:
        raise NotImplementedError(f"IpmiPowerCycle: not implemented ({node.name})")


class IloColdBoot(RebootMethod):
    """Stub: a cold boot through HPE iLO."""

    @override
    def start(self, node: Node) -> None:
        raise NotImplementedError(f"IloColdBoot: not implemented ({node.name})")


__all__ = ["Command", "IloColdBoot", "IpmiPowerCycle", "RebootMethod", "Ssh"]
