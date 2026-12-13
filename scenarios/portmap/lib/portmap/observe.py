"""The observation window: the samplers run while the action runs and until portmap is quiet."""

import datetime
import time
from collections.abc import Callable

from ktest_api import Node
from ktest import Observation, Test

from .checks import check_errors, check_pileup
from .testbed import Testbed

SAMPLERS = ("xtables_lock", "cni_exec", "procs")
QUIET = 20.0  # seconds. The observation ends when no portmap process has run for this time,
QUIET_MAX = "15m"  # or at this time. Then the check "the portmap work ends" fails.


def watch(t: Test, testbed: Testbed, action: Callable[[], None], whole_boot: bool = False) -> Observation:
    """Observe the node while `action` runs. Continue until no portmap process has run for QUIET
    seconds. The portmap work can continue after the pods are done: when kubelet stops a CNI call at
    its limit, portmap continues without a parent. Then check the results. The journal check starts
    at the start of the observation. With whole_boot, it starts at the start of the boot. Use
    whole_boot when the action reboots the node."""
    node = testbed.node
    before = testbed.rules()
    start = None if whole_boot else datetime.datetime.now(datetime.UTC)
    with t.observe(node, *SAMPLERS) as obs:
        action()
        with t.step("wait until portmap is quiet", node=node):
            quiet = _wait_quiet(t, node)
    with t.step("check", node=node):
        t.check(f"the portmap work ends: no portmap process for {QUIET:.0f}s within {QUIET_MAX}", quiet, node=node)
        check_pileup(t, node, obs)
        check_errors(t, testbed, start, before)
    return obs


def _wait_quiet(t: Test, node: Node) -> bool:
    """Return True when no portmap process has run for QUIET seconds. Return False after QUIET_MAX."""
    since = [time.monotonic()]
    return t.wait.until(lambda: _quiet(node, since),
                        timeout=QUIET_MAX,
                        interval=1,
                        what="portmap is quiet",
                        on_timeout="return") is not None


def _quiet(node: Node, since: list[float]) -> bool:
    """since[0]: the last time that a portmap process ran. Return True after QUIET seconds without one."""
    if node.run("pgrep -x portmap", check=False, timeout=30).ok:
        since[0] = time.monotonic()
    return time.monotonic() - since[0] >= QUIET
