"""Lab step before some batches: wait until Flannel is ready on the node and at most 2 of its pods are not
Running, for at most 400 s (checking every 10 s), then go on either way. Not a test: it changes and checks
nothing. (lab: settle_node in hardening21/24.sh)"""

from flannel.lab import Lab

from ktest import Test, scenario

MOST_NOT_RUNNING = 2


@scenario(requires=["node.exec"])
def settle_node(t: Test) -> None:
    lab = Lab(t)

    def settled_enough() -> bool:
        if not lab.flannel_ready():
            return False
        not_running = [p for p in t.k8s.pods(node=lab.node) if p.state != "Running"]
        return len(not_running) <= MOST_NOT_RUNNING

    try:
        t.wait.until(settled_enough, timeout=400, interval=10, what=f"{lab.node.name} settled enough")
    except TimeoutError:
        t.log(f"{lab.node.name} not settled after 400 s; going on, as the lab script did")
