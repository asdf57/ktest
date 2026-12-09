"""Does portmap v0.8.6 pile up when a node with many pods reboots? (Expected: yes, so the test fails.)

Install portmap v0.8.6 on the first node of the workers group. Add Services until the cluster has
25,000, start up to 100 pods on the node, and wait until kube-proxy has programmed the rules. Then
reboot the node. While the pods start again, count the iptables, ip6tables and portmap processes
(exact exec events from early in the boot, and ps each 0.1 s when SSH answers) and the waiters on the
xtables lock. The test fails if the processes pile up, a portmap call does not end, or kubelet stops
a CNI call at its 120 s limit. After a reboot, the runtime sends a DEL for each old pod sandbox, and
on v0.8.6 each DEL runs about 16 iptables commands. portmap_v087_reboot.py is the same test with the
fixed portmap. lib/portmap.py has the details.

Set `vars.portmap.reboot_command` in the site file to reboot through a power controller; the
default is systemctl reboot over SSH.
"""

from portmap import V086, reboot_test

from ktest import Test, scenario


@scenario()
def portmap_v086_reboot(t: Test) -> None:
    reboot_test(t, V086)
