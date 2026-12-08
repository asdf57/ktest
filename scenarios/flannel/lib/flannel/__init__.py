"""Flannel boot trials: reboot the lab node under one case's conditions and check that it recovers.

The fix under test is the node's startup script (flannel-first, versions guard-vN in the site's
script_dir). After a reboot it holds kube-proxy (cgroup freezer) and portmap (a stub bind-mounted over
/opt/cni/bin/portmap) back until Flannel writes /run/flannel/subnet.env, so Flannel's iptables commands
do not queue behind theirs on the global xtables lock. cases.py lists the trials; trial.py runs one.

Lab paths come from the site file's `vars.flannel` (conditions.Lab has the defaults).
"""

from .cases import CASES, Case
from .reboot import Trial

__all__ = ["CASES", "Case", "Trial"]
