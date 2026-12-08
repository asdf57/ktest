"""The settings that each demo uses: the reboot lab, as its runner container sees it (the Ansible
inventory and the management key; the kubeconfig comes from $KUBECONFIG).

To use the demos with a different cluster, set these environment variables:
    KTEST_SITE=<site file>       use this ktest site file, not the lab's inventory
    KTEST_NODE=<node name>       the node that the demos use (default: beelink)
"""

import os
import sys

from ktest import KtestConfig, RebootMethod, reboot

NODE = os.environ.get("KTEST_NODE", "beelink")

# In the lab, the platform operator controls the power of the nodes. This script asks the operator
# for the reboot.
OPERATOR_SCRIPT = "/work/ktest-site/reboot-via-operator.sh"


def config() -> KtestConfig:
    """The KtestClient settings. A demo adds keywords: KtestClient(config(), yes=True)."""
    cfg: KtestConfig = {
        "inventory": "/homelab/inventory/inventory.yaml",
        "ssh_key": "~/.ssh/id_ansible_mgmt",  # or {"beelink": "~/.ssh/a", "zima": "~/.ssh/b"} for a key per node
        "out": sys.stderr,  # the ktest log; the report of the demo goes to stdout
    }
    if site := os.environ.get("KTEST_SITE"):
        cfg = {"site": site, "out": sys.stderr}
    return cfg


def reboot_method() -> RebootMethod:
    """The reboot method for the node: the lab's operator script, or systemctl reboot over SSH
    (reboot.Ssh) for a different cluster."""
    if os.environ.get("KTEST_SITE"):
        return reboot.Ssh()
    return reboot.Command(OPERATOR_SCRIPT)
