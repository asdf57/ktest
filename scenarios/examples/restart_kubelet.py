"""Does a node recover when kubelet restarts?

Restart kubelet on the node (--set node=<name>). Then check that the node becomes Ready again and
that its pods settle. Record the time that the recovery takes.
"""

import time

from ktest import Test, param, scenario

PARAMS = {
    "node": param(str, doc="the node where kubelet restarts"),
    "restarts": param(int, 1, doc="the number of kubelet restarts"),
}


@scenario(params=PARAMS)
def restart_kubelet(t: Test, node: str, restarts: int) -> None:
    target = t.node(node)

    with t.step("the node is healthy before the test", node=target):
        t.check("pods settled before the restart", t.wait.pods_settled(target, timeout="5m"))

    for attempt in range(1, restarts + 1):
        with t.step(f"restart kubelet ({attempt} of {restarts})", node=target):
            started = time.monotonic()
            target.run("systemctl restart kubelet", sudo=True)
            # If the node is not Ready in time, this raises an exception, and the test stops.
            t.check("node Ready after the restart", t.wait.node_ready(target, timeout="3m"))
            # If the pods do not settle, the check fails, but the other restarts still run.
            settled = t.wait.pods_settled(target, timeout="5m", on_timeout="return")
            t.check("pods settled after the restart", settled, node=target)
            t.metric("recovery_after_kubelet_restart", time.monotonic() - started, unit="s", node=target)

    # ktest collects this when the test ends: after a pass and after a failure.
    t.collect(target, "kubelet.log", "journalctl -u kubelet -b --no-pager -n 300")
