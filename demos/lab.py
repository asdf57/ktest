"""The settings that each demo uses: the reboot lab, as its runner container sees it (the Ansible
inventory and the management key; the kubeconfig comes from $KUBECONFIG).

To use the demos with a different cluster, set these environment variables:
    KTEST_SITE=<site file>       use this ktest site file, not the lab's inventory
    KTEST_NODE=<node name>       the node that the demos use (default: beelink)
"""

import json
import os
import sys

from ktest_api import Config, JSONInput, Node, RebootMethod, reboot
from ktest_api._json import plain

from ktest.engine.site import load

NODE = os.environ.get("KTEST_NODE", "beelink")

# In the lab, the platform operator controls the power of the nodes. This script asks the operator
# for the reboot.
OPERATOR_SCRIPT = "/work/ktest-site/reboot-via-operator.sh"


def config() -> Config:
    """The settings of the session. A demo adds keywords: connect(config(), yes=True)."""
    cfg: Config = {
        "inventory": "/homelab/inventory/inventory.yaml",
        "ssh_key": "~/.ssh/id_ansible_mgmt",  # or {"beelink": "~/.ssh/a", "zima": "~/.ssh/b"} for a key per node
        "out": sys.stderr,  # the ktest log; the report of the demo goes to stdout
    }
    if site := os.environ.get("KTEST_SITE"):
        cfg = {"site": load(site)[0], "out": sys.stderr}  # ktest reads its site file and gives the site to ktest_api
    return cfg


def reboot_method() -> RebootMethod:
    """The reboot method for the node: the lab's operator script, or systemctl reboot over SSH
    (reboot.Ssh) for a different cluster."""
    if os.environ.get("KTEST_SITE"):
        return reboot.Ssh()
    return reboot.Command(OPERATOR_SCRIPT)


def report(name: str,
           ok: object,
           node: Node | str | None = None,
           evidence: JSONInput = None,
           severity: str = "fail") -> bool:
    """Print a result line: "ok", "FAIL" or "warn", the name and the node. A result that is not ok
    also prints the evidence. The arguments are those of t.check in a ktest scenario."""
    word = "ok  " if ok else ("warn" if severity == "warn" else "FAIL")
    where = f" [{node.name if isinstance(node, Node) else node}]" if node else ""
    print(f"{word} {name}{where}")
    if not ok and evidence is not None:
        print("     " + json.dumps(plain(evidence)))
    return bool(ok)
