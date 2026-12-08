"""The Flannel lab trials of 2026-11-12/13: one measured reboot of the lab node under named conditions,
doing exactly what the lab's trial.sh + ab-scale.sh did. cases.py lists them; trial.py runs one.

Words the trials use:

- startup script (flannel-first, versions guard-vN): the node-side fix under test. After a reboot it lets
  Flannel program its iptables rules before anything else uses iptables: on iptables-legacy every command
  rewrites a whole table under one global lock (/run/xtables.lock), so Flannel's few commands otherwise
  queue behind kube-proxy's and portmap's. It holds them back until Flannel writes /run/flannel/subnet.env
  or its time limit passes.
- hold script / hold service: that script and its systemd unit (flannel-first.service); "the hold" is
  what it holds back.
- held (frozen) kube-proxy: during the hold kube-proxy is frozen with the cgroup v1 freezer; "thawed"
  means released.
- gated portmap: during the hold a stub is bind-mounted over /opt/cni/bin/portmap. It answers ADD with
  "try again later" and DEL with success; "the real plugin" means the stub is gone.
- hold mounts: the stub's bind mount and the script's tmpfs (/run/flannel-startup-hold).
- STALL: Flannel still not ready 20 min into the boot; the lab ended such trials early.
- settled: the node reports its new boot, is Ready, Flannel wrote /run/flannel/subnet.env, and every pod
  on it is Running and ready.
- lab label: the lab's short name for a combination of conditions (envapi-late240-c5-hp8, ...); each
  Conditions option documents its part. Results are matched with the lab's runs by it.

Lab paths (node, startup script dir, play locations) come from the site file's `vars.flannel`; see
lab.DEFAULTS.
"""

from .cases import CASES, Case
from .conditions import Chaos, Conditions
from .reboot import Trial, TrialResult

__all__ = ["CASES", "Case", "Chaos", "Conditions", "Trial", "TrialResult"]
