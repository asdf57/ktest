"""Reboot the node and time its recovery, end to end: the reboot goes through the lab's operator
(a guarded, journalled reboot - the boot ID must change or it raises), samplers run from early in
the new boot, and the script reports when each milestone came - SSH back, containerd and kubelet
active, node Ready, every pod settled - plus the worst pressure seen while it came up.

    python3 demos/reboot_timeline.py           # asks before rebooting; --yes to skip the question
"""

import sys
import time

from lab import NODE, config

from ktest import KtestClient

with KtestClient(config(), reboot="/work/ktest-site/reboot-via-operator.sh", yes="--yes" in sys.argv) as api:
    node = api.node(NODE)
    api.wait.pods_settled(node, timeout="10m", record="pods settled before the reboot")

    with api.observe(node, "pressure") as obs:
        started = time.monotonic()
        boot = node.reboot()  # returns once SSH answers with a new boot ID
        ssh_back = time.monotonic() - started
        api.wait.node_ready(node, boot_id=boot.new_boot_id, timeout="10m", record="node Ready after the reboot")
        ready = time.monotonic() - started
        settled = api.wait.pods_settled(node,
                                        timeout="15m",
                                        on_timeout="return",
                                        record="pods settled after the reboot")
        settled_after = time.monotonic() - started

    tl = node.boot_timeline(units=["containerd.service", "kubelet.service"])
    worst = obs.summary("pressure", node).obj("max")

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
    print("  worst pressure while coming up (avg10 %): " +
          ", ".join(f"{k} {worst.float(k):.1f}" for k in sorted(worst) if k.endswith("some_avg10")))

    api.metric("ssh_back_after_reboot", ssh_back, unit="s", node=node)
    api.metric("ready_after_reboot", ready, unit="s", node=node)
    api.metric("settled_after_reboot", settled_after, unit="s", node=node)
