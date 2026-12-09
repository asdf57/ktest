"""Do the pods start again without a portmap pile-up after a reboot on portmap v0.8.7? (Expected: yes,
so the test passes.)

The same test as portmap_v086_reboot.py, with portmap v0.8.7: the load, then a reboot of the node.
v0.8.7 runs no iptables commands for the DEL of a pod without hostPorts. lib/portmap.py has the
details.
"""

from portmap import V087, reboot_test

from ktest import Test, scenario


@scenario()
def portmap_v087_reboot(t: Test) -> None:
    reboot_test(t, V087)
