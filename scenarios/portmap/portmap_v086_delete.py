"""Does portmap v0.8.6 pile up when many pods stop at the same time? Expected: yes. The test fails.

The test installs portmap v0.8.6 on the first node of the workers group. It adds Services until the
cluster has 25,000. It starts up to 100 pods on the node and waits until kube-proxy has written the
rules. Then it stops all the pods at the same time.

While the pods stop, the test counts the iptables, ip6tables and portmap processes on the node. It
also counts the processes that wait for the xtables lock. The test fails if the processes pile up,
if a portmap call does not end, or if kubelet stops a CNI call at its 120 s limit.

On v0.8.6, the DEL of each pod runs approximately 16 iptables commands. For this reason, the test
is expected to fail. portmap_v087_delete.py is the same test with the fixed portmap. For details,
see scenarios/lib/portmap.py.
"""

from portmap import V086, delete_test

from ktest import Test, scenario


@scenario()
def portmap_v086_delete(t: Test) -> None:
    delete_test(t, V086)
