"""Is the tc rule there, in the expected mode, and does it match traffic?

Add a clsact qdisc and an ingress flower filter for ICMP to an interface of the first node of the
workers group. The test removes them at its start and at its end. Then check:
- the kernel accepts the filter, and the qdisc and the filter are there;
- the filter is in software, or with --set offloaded=true in hardware. On a NIC that offloads flower
  rules, this check finds a kernel or driver upgrade that stops the offload;
- the filter matches traffic: its packet counter increases by the number of pings.

On a real site, do not add the rule. Use the checks on the rules that the system adds.
"""

from ktest_api import Node, NotFound, TcState

from ktest import Test, param, scenario

ICMP = {"keys": {"ip_proto": "icmp"}}
PINGS = 5
PARAMS = {
    "dev": param(str, "eth0", doc="the interface that gets the rule"),
    "offloaded": param(bool, False, doc="expect the filter in hardware (in_hw), not in software"),
}


def target(t: Test) -> Node:
    workers = t.nodes.group("workers")
    if not workers:
        raise RuntimeError('the inventory has no node in the group "workers"')
    return workers[0]


def tc_state(node: Node, dev: str) -> TcState:
    """The tc state of the device. Raises NotFound if the device does not exist."""
    state = node.netns.tc(dev)
    if state is None:
        raise NotFound(f"{node.name}: no device {dev}")
    return state


def clean(t: Test, dev: str) -> None:
    """Idempotent: delete the clsact qdisc (and with it the filter) only if it is there."""
    target(t).run(f"! tc qdisc show dev {dev} | grep -q clsact || tc qdisc del dev {dev} clsact", sudo=True)


@scenario(params=PARAMS)
def tc_rules(t: Test, dev: str, offloaded: bool) -> None:
    node = target(t)
    others = t.nodes.others(node)
    if not others:
        raise RuntimeError(f"the inventory has no node other than {node.name} to send from")
    sender = others[0]
    with t.step("clean up leftovers", node=node):
        clean(t, dev)

    try:
        with t.step("add the rule", node=node):
            node.run(f"tc qdisc add dev {dev} clsact", sudo=True)
            skip = "skip_sw" if offloaded else "skip_hw"
            added = node.run(
                f"tc filter add dev {dev} ingress pref 10 protocol ip flower {skip} ip_proto icmp action pass",
                sudo=True,
                check=False,
            )
            if not t.check("the kernel accepts the filter", added.ok, node=node, evidence=added):
                return

        with t.step("the rule is there", node=node):
            rules = tc_state(node, dev)
            t.check(rules.expect_qdisc("clsact"))
            t.check(rules.expect_filter("ingress", kind="flower", match=ICMP, offloaded=offloaded))

        with t.step("the rule matches traffic", node=node):
            before = tc_state(node, dev).packets("ingress", kind="flower", match=ICMP)
            t.check(sender.netns.probe(node.netns).count(PINGS).run().expect_reachable())
            after = tc_state(node, dev).packets("ingress", kind="flower", match=ICMP)
            t.check(
                f"the filter counts the {PINGS} pings",
                after - before >= PINGS,
                node=node,
                evidence={"packets_before": before, "packets_after": after},
            )
    finally:
        with t.step("cleanup", node=node):
            clean(t, dev)
