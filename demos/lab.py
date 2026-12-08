"""The client config every demo starts from: the reboot lab as seen from its runner container
(the Ansible inventory and the management key; the kubeconfig comes from $KUBECONFIG).

Elsewhere, point the demos at your own cluster without editing them:
    KTEST_SITE=<site file>       use a ktest site file instead of the lab's inventory
    KTEST_NODE=<node name>       the node to work on (default beelink)
"""

import os
import sys

from ktest import KtestConfig

NODE = os.environ.get("KTEST_NODE", "beelink")


def config() -> KtestConfig:
    """Add to it per demo with keywords: KtestClient(config(), dry_run=True)."""
    cfg: KtestConfig = {
        "inventory": "/homelab/inventory/inventory.yaml",
        "ssh_key": "~/.ssh/id_ansible_mgmt",  # or {"beelink": "~/.ssh/a", "zima": "~/.ssh/b"} for a key per node
        "results": "demo-runs",
        "out": sys.stderr,  # ktest's own log; the demo's report goes to stdout
    }
    if site := os.environ.get("KTEST_SITE"):
        cfg = {"site": site, "out": sys.stderr}
    return cfg
