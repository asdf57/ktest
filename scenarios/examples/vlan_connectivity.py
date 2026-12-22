"""Do VLAN subinterfaces connect the correct interfaces, and only those?

Add VLAN subinterfaces on two nodes. The test removes them at its start and at its end.

    node A: <parent>.100  192.168.100.1/24  MTU 1400     <parent>.200  192.168.150.1/24
    node B: <parent>.100  192.168.100.2/24  MTU 1400     <parent>.300  192.168.150.2/24

Then check:
- the interfaces are up and have the correct VLAN IDs;
- on the same VLAN (100), each node reaches the other node. The probe goes out through the VLAN
  interface and comes in on the VLAN interface of the other node. The path carries packets of 1400
  bytes, but not larger packets (the MTU of the interface);
- with different VLAN tags (200 and 300), no packets go through. The two addresses are in the same
  subnet, so only the tag keeps them apart.
"""

from ktest_api import Node, NodeGroup

from ktest import Test, param, scenario

SAME_VLAN = 100
APART = (200, 300)
MTU = 1400
PARAMS = {"parent": param(str, "eth0", doc="the parent interface of the VLANs")}


def add_vlans(node: Node, parent: str, same_address: str, apart_vlan: int, apart_address: str) -> tuple[str, str]:
    """Add the two VLAN interfaces of the node. Return their names: the same VLAN, then the VLAN apart."""
    return add_vlan(node, parent, SAME_VLAN, same_address, MTU), add_vlan(node, parent, apart_vlan, apart_address)


def add_vlan(node: Node, parent: str, vlan_id: int, address: str, mtu: int | None = None) -> str:
    """Add a VLAN interface with its address, and bring it up. Return its name."""
    name = f"{parent}.{vlan_id}"
    node.netns.add_vlan(parent, vlan_id, name)
    if mtu is not None:
        # ktest-api has no call that sets the MTU.
        node.run(["ip", "link", "set", "dev", name, "mtu", str(mtu)], sudo=True)
    node.netns.add_address(name, address)
    node.netns.set_link(name, up=True)  # the parent must be up: else ip fails ("Network is down")
    return name


def clean(node: Node, parent: str) -> None:
    """Idempotent: delete the VLAN interfaces of the test on the node, if they are there. The names are
    fixed, so this also removes the interfaces of an earlier run that stopped."""
    for vlan_id in (SAME_VLAN, *APART):
        name = f"{parent}.{vlan_id}"
        if node.netns.interface(name) is not None:
            # ktest-api has no call that deletes a link by name: only the Handle of add_vlan() does.
            node.run(["ip", "link", "delete", "dev", name], sudo=True)


@scenario(params=PARAMS)
def vlan_connectivity(t: Test, parent: str) -> None:
    pair = NodeGroup(list(t.nodes)[:2])
    with t.step("clean up leftovers"):
        pair.run(lambda node: clean(node, parent))
    try:
        run(t, pair, parent)
    finally:
        with t.step("cleanup"):
            pair.run(lambda node: clean(node, parent))


def run(t: Test, pair: NodeGroup, parent: str) -> None:
    node_a, node_b = pair
    other = {node_a.name: node_b, node_b.name: node_a}
    # For each node: the address on the same VLAN, its VLAN apart, and the address on that VLAN.
    plan = {node_a.name: ("192.168.100.1/24", APART[0], "192.168.150.1/24")}
    plan[node_b.name] = ("192.168.100.2/24", APART[1], "192.168.150.2/24")

    with t.step("add the VLAN interfaces"):
        added = pair.run(lambda node: add_vlans(node, parent, *plan[node.name]))
        same = {node.name: names[0] for node, names in zip(pair, added)}
        apart = {node.name: names[1] for node, names in zip(pair, added)}

    with t.step("the interfaces are up and have their VLAN IDs"):
        found = pair.run(lambda node: (node.netns.interface(same[node.name]), node.netns.interface(apart[node.name])))
        for node, interfaces in zip(pair, found):
            for interface, vlan_id in zip(interfaces, (SAME_VLAN, plan[node.name][1])):
                t.check(
                    f"{node.name}: VLAN {vlan_id} is there and up",
                    interface is not None and interface.vlan_id == vlan_id and interface.up,
                    node=node,
                    evidence={"vlan_id": interface.vlan_id, "up": interface.up} if interface else None,
                )

    with t.step(f"the same VLAN ({SAME_VLAN}) connects in both directions"):
        # Both nodes probe at the same time.
        results = pair.run(
            lambda n: n.netns.probe(other[n.name].netns.at(same[other[n.name].name])).via(same[n.name]).run()
        )
        for node, result in zip(pair, results):
            t.check(result.expect_reachable())
            t.check(result.expect_path(out=same[node.name], arrives_on=same[other[node.name].name]))
            t.check(result.expect_mtu(MTU))

    with t.step("different VLAN tags stay apart in both directions"):
        results = pair.run(
            lambda n: n.netns.probe(other[n.name].netns.at(apart[other[n.name].name])).via(apart[n.name]).count(2).run()
        )
        for result in results:
            t.check(result.expect_unreachable())
