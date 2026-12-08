"""Reboot mechanisms for node.reboot(via=...).

node.reboot() has three steps: ktest reads the boot ID, the mechanism issues the reboot, and ktest
waits for a new boot ID. A mechanism only issues the reboot: it takes the node and returns an exit
code (0: the reboot was issued). Thus a new mechanism is one function:

    def power_cycle(node: Node) -> int:
        return shell(f"./bmc-cycle.sh {node.address}", check=False).rc

    node.reboot(via=power_cycle)

A mechanism for one site or one family of tests goes next to those tests, or in ktest/ext/.
"""

from ._api import Node, RebootMechanism, shell, ssh_reboot

ssh = ssh_reboot


def command(cmd: str) -> RebootMechanism:
    """A command on this machine that reboots the node: sh -c cmd in the site file's directory,
    with KTEST_NODE, KTEST_NODE_ADDRESS and KTEST_BOOT_ID set."""

    def run(node: Node) -> int:
        env = {"KTEST_NODE": node.name, "KTEST_NODE_ADDRESS": node.address, "KTEST_BOOT_ID": node.boot_id()}
        return shell(cmd, timeout="30m", check=False, env=env).rc

    run.__name__ = f"command({cmd})"
    return run


def ipmi_power_cycle(node: Node) -> int:
    """Stub: a cold boot through the node's BMC (ipmitool chassis power cycle)."""
    raise NotImplementedError(f"ipmi_power_cycle({node.name}): not implemented")


def ilo_cold_boot(node: Node) -> int:
    """Stub: a cold boot through HPE iLO."""
    raise NotImplementedError(f"ilo_cold_boot({node.name}): not implemented")


__all__ = ["RebootMechanism", "command", "ilo_cold_boot", "ipmi_power_cycle", "ssh"]
