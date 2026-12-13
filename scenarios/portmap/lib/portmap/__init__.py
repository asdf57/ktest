"""Shared code for the portmap tests (portmap_v086_*.py and portmap_v087_*.py).

The modules:
  tests.py      the two test flows: delete_test and reboot_test
  testbed.py    Testbed: the target node, the portmap version on it and the load
  manifests.py  the Kubernetes objects of the load
  observe.py    watch(): the samplers run while the action runs and until portmap is quiet
  checks.py     the checks and their limits
  versions.py   the portmap versions, and the download of their portmap binary
A test file imports only from this package: `from portmap import V086, delete_test`.

The problem:
In portmap v0.8.6, the DEL command has no `len(PortMaps) == 0` guard. Version v0.8.7 adds this
guard (containernetworking/plugins#509). On v0.8.6, the DEL of each pod runs approximately 16
iptables commands. This also occurs for a pod that has no hostPorts.

With iptables-legacy, each command writes the full NAT table again. The command holds the xtables
lock while it writes. With 25,000 Services, the NAT table has approximately 125,000 lines, and one
command takes 70-100 ms. When many pods stop at the same time, their portmap processes wait in a
queue for the lock.

Lab results on v0.8.6 (one worker, 4 CPUs):
  - 30 pods: 33 portmap processes at the same time. The longest call takes 42 s.
  - 80 pods: 83 portmap processes at the same time. Calls take up to 99 s. Pods stay Terminating
    for up to 160 s.
  - 106 pods: kubelet stops CNI calls at its 120 s limit and logs DeadlineExceeded. The portmap
    processes continue without a parent (ppid 1).
On v0.8.7, the same pods cause no iptables commands from portmap. The longest call takes 3 s.

The Debian package kubernetes-cni 0.8.7-00 contains the v0.8.6 plugins. For this reason, the tests
use the upstream release archives. They also examine the sha256 of portmap.

The setup:
  1. Install the portmap version on the first node of the `workers` group. The cleanup installs the
     original portmap again. The cleanup runs at the start and at the end of each test: it restores
     portmap, sets the CNI label again and deletes the namespace ktest-portmap.
  2. Add Services until the cluster has SERVICES Services (25,000). Each Service has one
     endpoint: a pause pod on a node that is not the target node.
  3. Start the work pods on the target node. These are pause pods without hostPorts.
  4. Wait until kube-proxy has written the rules.
Then the delete test stops the pods, or the reboot test reboots the node. The test looks for a
pile-up of portmap and iptables processes.

The reboot test:
After a reboot, the pile-up comes from DEL commands. When the CNI is not ready, the sandbox ADD of a
pod fails, and kubelet runs a DEL for the failed sandbox. If the CNI is ready before the pods start,
no DEL runs, and v0.8.6 passes. For this reason, the reboot test holds the CNI for CNI_HOLD
seconds after the boot (see the param cni_hold_label).

The reboot tests take two params:
  - reboot_command: a command on this machine that reboots the node. It gets KTEST_NODE and
    KTEST_BOOT_ID. Empty: systemctl reboot through SSH.
  - cni_hold_label: a node label "key=value" that the CNI DaemonSet needs, for example
    lab/flannel=yes. The test removes the label before the reboot. It sets the label again
    CNI_HOLD seconds after the new boot. While the label is removed, the CNI is not ready and each
    sandbox ADD fails. Then kubelet runs a DEL for each failed sandbox. These DEL commands cause the
    pile-up. Empty: no hold. Then the result depends on whether the CNI is late by chance.

Results on the lab node, 2026-12-09 (beelink: cgroup v1, iptables-legacy, 124,852 NAT lines, 99 pods):
  v0.8.6 delete  FAIL: 99 portmap processes at the same time. The median portmap DEL takes 112 s.
                 102 processes wait for the lock. kubelet logs DeadlineExceeded. All pods are gone
                 after 179 s.
  v0.8.7 delete  PASS: all pods are gone after 78 s.
  v0.8.6 reboot  FAIL (CNI held for 120 s): 101 portmap and 89 iptables processes at the same time.
                 All pods run again 3 min after Flannel starts.
  v0.8.7 reboot  PASS (CNI held for 120 s): all pods run again 54 s after Flannel starts.
Without the hold, the v0.8.6 reboot test failed one time (Flannel was late by chance) and passed
one time. The reboot tests ran without the startup hold script (flannel-first), as in production.
"""

from .tests import delete_test, reboot_test
from .versions import V086, V087

__all__ = ["V086", "V087", "delete_test", "reboot_test"]
