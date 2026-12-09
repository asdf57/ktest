"""Flannel boot trials: reboot the lab node under the conditions of one case, and check that the
node recovers.

The fix under test is the startup script of the node (flannel-first, versions guard-vN in
script_dir). After a reboot, the script holds back kube-proxy (with the cgroup freezer) and portmap
(with a stub that is bind-mounted over /opt/cni/bin/portmap) until Flannel writes
/run/flannel/subnet.env. Thus the iptables commands of Flannel do not wait behind the other
commands on the global xtables lock. cases.py has the cases; trial.py runs one case.

The lab paths come from `vars.flannel` in the site file. conditions.Lab has the defaults.
"""

from .cases import CASES, Case
from .reboot import Trial

__all__ = ["CASES", "Case", "Trial"]
