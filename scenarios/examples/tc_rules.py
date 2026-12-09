"""Is the tc rule there, in the expected mode, and does it match traffic?

Add a clsact qdisc and an ingress flower filter for ICMP to an interface of the node. The undo
removes them. Then check:
- the kernel accepts the filter, and the qdisc and the filter are there;
- the filter is in software, or with --set offloaded=true in hardware. On a NIC that offloads flower
  rules, this check finds a kernel or driver upgrade that stops the offload;
- the filter matches traffic: its packet counter increases by the number of pings.

On a real site, do not add the rule. Use the checks on the rules that the system adds.
"""

from ktest import Test, param, scenario

ICMP = {"keys": {"ip_proto": "icmp"}}
PINGS = 5
PARAMS = {
    "node": param(str, doc="the node that gets the rule"),
    "dev": param(str, "eth0", doc="the interface that gets the rule"),
    "offloaded": param(bool, False, doc="expect the filter in hardware (in_hw), not in software"),
}


@scenario(params=PARAMS)
def tc_rules(t: Test, node: str, dev: str, offloaded: bool) -> None:
    target = t.node(node)
    sender = t.nodes.others(target)[0]

    with t.step("add the rule", node=target):
        target.run(f"tc qdisc add dev {dev} clsact",
                   undo=f"! tc qdisc show dev {dev} | grep -q clsact || tc qdisc del dev {dev} clsact")
        skip = "skip_sw" if offloaded else "skip_hw"
        added = target.run(
            f"tc filter add dev {dev} ingress pref 10 protocol ip flower {skip} ip_proto icmp action pass", check=False)
        # If the kernel or the NIC cannot use the mode (for example skip_sw without offload), it refuses the rule.
        if not t.check("the kernel accepts the filter", added.ok, node=target, evidence=added):
            return

    with t.step("the rule is there", node=target):
        rules = target.tc(dev)
        rules.expect_qdisc("clsact")
        rules.expect_filter("ingress", kind="flower", match=ICMP, offloaded=offloaded)

    with t.step("the rule matches traffic", node=target):
        before = target.tc(dev).packets("ingress", kind="flower", match=ICMP)
        sender.probe(target).count(PINGS).run().expect_reachable()
        after = target.tc(dev).packets("ingress", kind="flower", match=ICMP)
        t.check(f"the filter counts the {PINGS} pings",
                after - before >= PINGS,
                node=target,
                evidence={
                    "packets_before": before,
                    "packets_after": after
                })
