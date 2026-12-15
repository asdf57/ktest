"""Does portmap v0.8.6 pile up when a node with many pods reboots? Expected: yes. The test fails.

The test installs portmap v0.8.6 on the first node of the workers group. It adds Services until the
cluster has 25,000. It starts up to 100 pods on the node and waits until kube-proxy has written the
rules. Then it reboots the node and holds the CNI for 120 s after the boot.

While the CNI is held, the sandbox ADD of each pod fails, and kubelet runs a DEL for each failed
sandbox. On v0.8.6, each DEL runs approximately 16 iptables commands. While the pods start again,
the test counts the iptables, ip6tables and portmap processes, and the processes that wait for the
xtables lock. The counts start early in the boot. The test fails if the processes pile up, if a
portmap call does not end, or if kubelet stops a CNI call at its 120 s limit.

portmap_v087_reboot.py is the same test with the fixed portmap. For details, see scenarios/lib/portmap.py.
"""

from portmap import REBOOT_PARAMS, V086, reboot_test

from ktest import Test, scenario


@scenario(params=REBOOT_PARAMS)
def portmap_v086_reboot(t: Test, reboot_command: str, cni_hold_label: str) -> None:
    reboot_test(t, V086, reboot_command, cni_hold_label)
