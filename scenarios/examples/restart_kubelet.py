"""Does a node recover when kubelet restarts?

Restarts kubelet on one disruptable node, then checks that the node turns Ready
again and that its pods settle, and records how long that took. The README's
"Writing a test" section walks through this file.
"""

import time

from ktest import Test, param, scenario


@scenario(
    requires=["node.exec"],
    params={"restarts": param(int, 1, doc="how many times to restart kubelet")},
)
def restart_kubelet(t: Test, restarts: int) -> None:
    node = t.nodes.pick(disruptable=True)

    with t.step("node is healthy before we start", node=node):
        t.wait.pods_settled(node, timeout="5m", check="pods settled before the restart")

    for attempt in range(1, restarts + 1):
        with t.step(f"restart kubelet ({attempt} of {restarts})", node=node):
            started = time.monotonic()
            node.exec("systemctl restart kubelet")

            # Raises (ending the test) if the node does not come back in time.
            t.wait.node_ready(node, timeout="3m", check="node Ready after the restart")
            # Pods that don't settle fail the check below, but the remaining restarts still run.
            settled = t.wait.pods_settled(node, timeout="5m", on_timeout="return")
            t.check("pods settled after the restart", settled, node=node)

            t.metric("recovery_after_kubelet_restart", time.monotonic() - started, unit="s", node=node)

    # Saved into the run directory when the test ends, pass or fail.
    node.collect("kubelet.log", "journalctl -u kubelet -b --no-pager -n 300")
