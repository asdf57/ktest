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

import dataclasses

from ktest_api import Node
from ktest import Test, param, scenario

SAME_VLAN = 100
APART = (200, 300)
MTU = 1400
PARAMS = {"parent": param(str, "eth0", doc="the parent interface of the VLANs")}


def add_vlan(node: Node, parent: str, vlan_id: int, address: str, mtu: int | None = None) -> str:
    name = f"{parent}.{vlan_id}"
    cmd = f"ip link add link {parent} name {name}"
    if mtu is not None:
        cmd += f" mtu {mtu}"
    cmd += f" type vlan id {vlan_id} && ip addr add {address} dev {name} && ip link set {name} up"
    node.run(cmd, sudo=True)
    return name


def clean(nodes: list[Node], parent: str) -> None:
    """Idempotent: delete the VLAN interfaces of the test, if they are there."""
    for node in nodes:
        for vlan_id in (SAME_VLAN, *APART):
            name = f"{parent}.{vlan_id}"
            node.run(f"! ip link show {name} > /dev/null 2>&1 || ip link del {name}", sudo=True)


@scenario(params=PARAMS)
def vlan_connectivity(t: Test, parent: str) -> None:
    node_a, node_b = list(t.nodes)[:2]
    with t.step("clean up leftovers"):
        clean([node_a, node_b], parent)
    try:
        run(t, node_a, node_b, parent)
    finally:
        with t.step("cleanup"):
            clean([node_a, node_b], parent)


def run(t: Test, node_a: Node, node_b: Node, parent: str) -> None:
    with t.step("add the VLAN interfaces"):
        same_a = add_vlan(node_a, parent, SAME_VLAN, "192.168.100.1/24", MTU)
        same_b = add_vlan(node_b, parent, SAME_VLAN, "192.168.100.2/24", MTU)
        apart_a = add_vlan(node_a, parent, APART[0], "192.168.150.1/24")
        apart_b = add_vlan(node_b, parent, APART[1], "192.168.150.2/24")

    with t.step("the interfaces are up and have their VLAN IDs"):
        vlans = [(node_a, same_a, SAME_VLAN), (node_a, apart_a, APART[0])]
        vlans += [(node_b, same_b, SAME_VLAN), (node_b, apart_b, APART[1])]
        for node, name, vlan_id in vlans:
            interface = next((i for i in node.interfaces() if i.name == name), None)
            t.check(
                f"{node.name}: {name} is VLAN {vlan_id} and up",
                interface is not None and interface.vlan_id == vlan_id and interface.up,
                node=node,
                evidence=dataclasses.asdict(interface) if interface else None,
            )

    # (source node, destination node, source interface, destination interface), in both directions
    same = ((node_a, node_b, same_a, same_b), (node_b, node_a, same_b, same_a))
    apart = ((node_a, node_b, apart_a, apart_b), (node_b, node_a, apart_b, apart_a))

    with t.step(f"the same VLAN ({SAME_VLAN}) connects in both directions"):
        for source, destination, source_if, destination_if in same:
            result = source.probe(destination.at(destination_if)).via(source_if).run()
            t.check(result.expect_reachable())
            t.check(result.expect_path(out=source_if, arrives_on=destination_if))
            t.check(result.expect_mtu(MTU))

    with t.step("different VLAN tags stay apart in both directions"):
        for source, destination, source_if, destination_if in apart:
            t.check(source.probe(destination.at(destination_if)).via(source_if).count(2).run().expect_unreachable())
