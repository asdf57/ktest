"""Do the pods stop without a portmap pile-up on portmap v0.8.7? (Expected: yes, so the test passes.)

The same test as portmap_v086_delete.py, with portmap v0.8.7: the load, then all pods stop at once.
v0.8.7 runs no iptables commands for the DEL of a pod without hostPorts, so no processes pile up on
the xtables lock. lib/portmap.py has the details.
"""

from portmap import V087, delete_test

from ktest import Test, scenario


@scenario()
def portmap_v087_delete(t: Test) -> None:
    delete_test(t, V087)
