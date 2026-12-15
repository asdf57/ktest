"""Do the pods stop without a portmap pile-up on portmap v0.8.7? Expected: yes. The test passes.

This is the same test as portmap_v086_delete.py, with portmap v0.8.7. The test adds the load, then
stops all pods at the same time. For the DEL of a pod without hostPorts, v0.8.7 runs no iptables
commands. For this reason, no processes pile up on the xtables lock. For details, see scenarios/lib/portmap.py.
"""

from portmap import V087, delete_test

from ktest import Test, scenario


@scenario()
def portmap_v087_delete(t: Test) -> None:
    delete_test(t, V087)
