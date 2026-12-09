"""Does portmap v0.8.6 pile up when a node with many pods reboots? Expected: yes. The test fails.

The test installs portmap v0.8.6 on the first node of the workers group. It adds Services until the
cluster has 25,000. It starts up to 100 pods on the node and waits until kube-proxy has written the
rules. Then it reboots the node and holds the CNI for 120 s after the boot.

While the CNI is held, the sandbox ADD of each pod fails, and kubelet runs a DEL for each failed
sandbox. On v0.8.6, each DEL runs approximately 16 iptables commands. While the pods start again,
the test counts the iptables, ip6tables and portmap processes, and the processes that wait for the
xtables lock. The counts start early in the boot. The test fails if the processes pile up, if a
portmap call does not end, or if kubelet stops a CNI call at its 120 s limit.

portmap_v087_reboot.py is the same test with the fixed portmap. For details, see lib/portmap.py.

Settings in the site file (`vars.portmap`):
  - reboot_command: a command that reboots the node, for example through a power controller.
    Default: systemctl reboot through SSH.
  - cni_hold_label: the node label that the CNI DaemonSet needs. Without it, the test does not hold
    the CNI, and the result depends on whether the CNI is late by chance.
"""

from portmap import V086, reboot_test

from ktest import Test, scenario


@scenario()
def portmap_v086_reboot(t: Test) -> None:
    reboot_test(t, V086)
