"""Do the pods start again without a portmap pile-up after a reboot on portmap v0.8.7? Expected: yes.

The test passes.

This is the same test as portmap_v086_reboot.py, with portmap v0.8.7. The test adds the load, then
reboots the node. For the DEL of a pod without hostPorts, v0.8.7 runs no iptables commands. For
details, see scenarios/lib/portmap.py.
"""

from portmap import REBOOT_PARAMS, V087, reboot_test

from ktest import Test, scenario


@scenario(params=REBOOT_PARAMS)
def portmap_v087_reboot(t: Test, reboot_command: str, cni_hold_label: str) -> None:
    reboot_test(t, V087, reboot_command, cni_hold_label)
