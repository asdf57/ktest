"""Reboot the node and time its recovery, end to end: the reboot goes through the lab's operator
(a guarded, journalled reboot - the boot ID must change or it raises), and the script reports when
each milestone came - SSH back, containerd and kubelet active, node Ready, every pod settled.
The samplers of ktest (pressure during the boot) are in the ktest scenario
scenarios/examples/observe_reboot.py.

    python3 demos/reboot_timeline.py           # asks before rebooting; --yes to skip the question
"""

import sys
import time

from lab import NODE, config, reboot_method

from ktest_api import connect

with connect(config(), yes="--yes" in sys.argv) as api:
    node = api.node(NODE)
    api.wait.pods_settled(node, timeout="10m")

    started = time.monotonic()
    boot = node.reboot(via=reboot_method())  # returns when SSH answers with a new boot ID
    ssh_back = time.monotonic() - started
    api.wait.node_ready(node, boot_id=boot.new_boot_id, timeout="10m")
    ready = time.monotonic() - started
    settled = api.wait.pods_settled(node, timeout="15m", on_timeout="return")
    settled_after = time.monotonic() - started

    tl = node.boot_timeline(units=["containerd.service", "kubelet.service"])

    print(
        f"{node.name}: boot {boot.old_boot_id and boot.old_boot_id[:8]} -> {boot.new_boot_id and boot.new_boot_id[:8]}")
    print("  since the reboot was issued:")
    print(f"    SSH back with the new boot   {ssh_back:6.0f}s")
    print(f"    node Ready in the API        {ready:6.0f}s")
    print(f"    every pod settled            {settled_after:6.0f}s" + ("" if settled else "  (NOT settled; gave up)"))
    print("  in the new boot (seconds since boot):")
    print(f"    userspace                    {tl.userspace or 0:6.1f}s")
    for name, unit in tl.units.items():
        print(f"    {name:<28} {unit.active or 0:6.1f}s")
