"""Do VLAN subinterfaces connect what they should, and only that?

Creates VLAN subinterfaces on two nodes (removed again at cleanup):

    node A: <parent>.100  192.168.100.1/24  MTU 1400     <parent>.200  192.168.150.1/24
    node B: <parent>.100  192.168.100.2/24  MTU 1400     <parent>.300  192.168.150.2/24

then checks:
- the interfaces exist with the right VLAN IDs and are up;
- on the same VLAN (100), each node reaches the other: the probe leaves through
  the VLAN interface, arrives on the other node's VLAN interface, and the path
  carries 1400-byte packets but not larger (the MTU set on it);
- across different VLAN tags (200 and 300), nothing gets through, although
  both addresses are in the same subnet: the tag alone keeps them apart.
"""

import dataclasses

from ktest import Node, Test, param, scenario

SAME_VLAN = 100
MTU = 1400


def add_vlan(node: Node, parent: str, vlan_id: int, address: str, mtu: int | None = None) -> str:
    name = f"{parent}.{vlan_id}"
    cmd = f"ip link add link {parent} name {name}"
    if mtu is not None:
        cmd += f" mtu {mtu}"
    cmd += f" type vlan id {vlan_id} && ip addr add {address} dev {name} && ip link set {name} up"
    # The undo is journalled before the change runs, so it must also succeed when there is nothing to remove.
    node.run(cmd, undo=f"! ip link show {name} > /dev/null 2>&1 || ip link del {name}")
    return name


@scenario(params={"parent": param(str, "eth0", doc="the interface the VLANs are made on")})
def vlan_connectivity(t: Test, parent: str) -> None:
    a, b = list(t.nodes)[:2]

    with t.step("create the VLAN interfaces"):
        same_a = add_vlan(a, parent, SAME_VLAN, "192.168.100.1/24", MTU)
        same_b = add_vlan(b, parent, SAME_VLAN, "192.168.100.2/24", MTU)
        lonely_a = add_vlan(a, parent, 200, "192.168.150.1/24")
        lonely_b = add_vlan(b, parent, 300, "192.168.150.2/24")

    with t.step("the interfaces are up with their VLAN IDs"):
        for node, wanted in ((a, {same_a: SAME_VLAN, lonely_a: 200}), (b, {same_b: SAME_VLAN, lonely_b: 300})):
            found = {i.name: i for i in node.interfaces()}
            for name, vlan_id in wanted.items():
                interface = found.get(name)
                ok = interface is not None and interface.vlan_id == vlan_id and interface.up
                t.check(f"{node.name}: {name} is VLAN {vlan_id} and up",
                        ok,
                        node=node,
                        evidence=dataclasses.asdict(interface) if interface else None)

    with t.step(f"same VLAN ({SAME_VLAN}) connects, both ways"):
        for source, destination, source_if, destination_if in ((a, b, same_a, same_b), (b, a, same_b, same_a)):
            result = source.probe(destination.at(destination_if)).via(source_if).run()
            result.expect_reachable()
            result.expect_path(out=source_if, arrives_on=destination_if)
            result.expect_mtu(MTU)

    with t.step("different VLAN tags stay apart, both ways"):
        for source, destination, source_if, destination_if in ((a, b, lonely_a, lonely_b), (b, a, lonely_b, lonely_a)):
            source.probe(destination.at(destination_if)).via(source_if).count(2).run().expect_unreachable()
