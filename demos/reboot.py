"""Reboot the node one time, and see what ktest does.

node.reboot() has three steps:
1. ktest checks the guards (one node at a time; a question on the terminal) and reads the boot ID.
2. The reboot method starts the reboot (here: the lab's method, see lab.py).
3. ktest waits until the node answers with a new boot ID.
If the boot ID does not change, node.reboot() raises an exception.

After the reboot, wait.node_ready() waits until the API reports the node Ready with the new boot
ID. That wait also releases the guard, so another node can reboot.

    python3 demos/reboot.py           # asks before the reboot; --yes to skip the question
"""

import sys

from lab import NODE, config, reboot_method

from ktest import KtestClient

with KtestClient(config(), yes="--yes" in sys.argv) as api:
    node = api.node(NODE)
    print(f"{node.name}: boot ID before the reboot: {node.boot_id()}")

    boot = node.reboot(via=reboot_method(), timeout="20m")
    print(f"{node.name}: boot ID after the reboot:  {boot.new_boot_id}")
    print(f"  reboot started: {boot.raw.str('issued_at')}")
    print(f"  node went down: {boot.raw.get('down_at') or 'not seen'}")  # null if ktest did not see it
    print(f"  node came back: {boot.raw.str('up_at')}")

    ready = api.wait.node_ready(node, boot_id=boot.new_boot_id, timeout="10m")
    print(f"  node Ready in the API {ready.elapsed:.0f}s after it came back")
