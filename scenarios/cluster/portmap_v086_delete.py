"""Does portmap v0.8.6 pile up when many pods stop at once? (Expected: yes, so the test fails.)

Install portmap v0.8.6 on the first node of the workers group. Add Services until the cluster has
25,000, start up to 100 pods on the node, and wait until kube-proxy has programmed the rules. Then
stop all the pods at once. While they go, count the iptables, ip6tables and portmap processes on the
node (ps each 0.1 s, and exact exec events), and the waiters on the xtables lock. The test fails if
the processes pile up, a portmap call does not end, or kubelet stops a CNI call at its 120 s limit.
On v0.8.6 the DEL of each pod runs about 16 iptables commands, so the test is expected to fail.
portmap_v087_delete.py is the same test with the fixed portmap. lib/portmap.py has the details.
"""

from portmap import V086, delete_test

from ktest import Test, scenario


@scenario()
def portmap_v086_delete(t: Test) -> None:
    delete_test(t, V086)
