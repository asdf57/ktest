"""Does portmap v0.8.6 pile up when a node with many pods reboots? Expected: yes. The test fails.

The test installs portmap v0.8.6 on the first node of the workers group. It adds Services until the
cluster has 25,000. It starts up to 100 pods on the node and waits until kube-proxy has written the
rules. Then it reboots the node and holds the CNI for 120 s after the boot.

While the CNI is held, the sandbox ADD of each pod fails, and kubelet runs a DEL for each failed
sandbox. On v0.8.6, each DEL runs approximately 16 iptables commands. While the pods start again,
the test counts the iptables, ip6tables and portmap processes, and the processes that wait for the
xtables lock. The counts start early in the boot. The test fails if the processes pile up, if a
portmap call does not end, or if kubelet stops a CNI call at its 120 s limit.

portmap_v087_reboot.py is the same test with the fixed portmap. For details, see lib/portmap/.

The param `reboot_command` is a command that reboots the node, for example through a power
controller. Default: systemctl reboot through SSH.

The param `cni_hold_label` is the node label that the CNI DaemonSet needs, for example
lab/flannel=yes. Without it, the test does not hold the CNI, and the result depends on whether the
CNI is late by chance.
"""

from portmap import V086, reboot_test

from ktest import Test, param, scenario

PARAMS = {
    "reboot_command": param(
        str,
        default="",
        doc="a command on this machine that reboots the node (it gets KTEST_NODE and KTEST_BOOT_ID); empty: SSH",
    ),
    "cni_hold_label": param(
        str, default="", doc="the node label key=value that the CNI DaemonSet needs; empty: no hold"
    ),
}


@scenario(params=PARAMS)
def portmap_v086_reboot(t: Test, reboot_command: str, cni_hold_label: str) -> None:
    reboot_test(t, V086, reboot_command, cni_hold_label)
