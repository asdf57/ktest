"""Do the pods start again without a portmap pile-up after a reboot on portmap v0.8.7? Expected: yes.
The test passes.

This is the same test as portmap_v086_reboot.py, with portmap v0.8.7. The test adds the load, then
reboots the node. For the DEL of a pod without hostPorts, v0.8.7 runs no iptables commands. For
details, see lib/portmap.py.
"""

from portmap import V087, reboot_test

from ktest import Test, param, scenario

PARAMS = {
    "reboot_command": param(str, default="", doc="a command that reboots the node (reboot.Command); empty: SSH"),
    "cni_hold_label": param(str,
                            default="",
                            doc="the node label key=value that the CNI DaemonSet needs; empty: no hold"),
}


@scenario(params=PARAMS)
def portmap_v087_reboot(t: Test, reboot_command: str, cni_hold_label: str) -> None:
    reboot_test(t, V087, reboot_command, cni_hold_label)
