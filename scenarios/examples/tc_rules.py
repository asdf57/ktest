"""Are the expected tc rules programmed, in the expected mode, and do they match traffic?

Installs a clsact qdisc and an ingress flower filter for ICMP on one node's
interface (removed again at cleanup), then checks:
- the kernel accepts the filter, and the qdisc and the filter are there;
- the filter is in software, or with --set offloaded=true in hardware: on a NIC
  that offloads flower rules this is the check that catches a kernel or driver
  upgrade silently dropping the offload;
- the filter actually matches: its packet counter grows by the probe's pings.

On a real site, skip the install and point the checks at the rules your
system programs.
"""

from ktest import Test, param, scenario

ICMP = {"keys": {"ip_proto": "icmp"}}
PINGS = 5
    

@scenario(
    requires=["node.exec"],
    params={
        "dev": param(str, "eth0", doc="the interface to put the rule on"),
        "offloaded": param(bool, False, doc="expect the filter in hardware (in_hw), not software"),
    },
)
def tc_rules(t: Test, dev: str, offloaded: bool) -> None:
    node = t.nodes.pick(disruptable=True)
    sender = [n for n in t.nodes if n.name != node.name][0]

    with t.step("install the rule", node=node):
        node.exec(f"tc qdisc add dev {dev} clsact",
                  undo=f"! tc qdisc show dev {dev} | grep -q clsact || tc qdisc del dev {dev} clsact")
        skip = "skip_sw"
        if not offloaded:
            skip = "skip_hw"
        added = node.exec(f"tc filter add dev {dev} ingress pref 10 protocol ip flower {skip} ip_proto icmp action pass",
                          check=False)
        if t.dry_run:
            return
        # A kernel or NIC that cannot do the requested mode rejects the rule here (e.g. skip_sw without offload).
        if not t.check("the kernel accepted the filter", added.ok, node=node, evidence=added):
            return

    with t.step("the rule is programmed", node=node):
        rules = node.tc(dev)
        rules.expect_qdisc("clsact")
        rules.expect_filter("ingress", kind="flower", match=ICMP, offloaded=offloaded)

    with t.step("the rule matches traffic", node=node):
        before = node.tc(dev).packets("ingress", kind="flower", match=ICMP)
        sender.probe(node).count(PINGS).run().expect_reachable()
        after = node.tc(dev).packets("ingress", kind="flower", match=ICMP)
        t.check(f"the filter counted the {PINGS} pings", after - before >= PINGS, node=node,
                evidence={"packets_before": before, "packets_after": after})
