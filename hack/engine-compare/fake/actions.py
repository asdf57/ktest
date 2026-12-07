from ktest import Node, Test, action


@action(reboots=True, timeout="60s")
def power_cycle(t: Test, node: Node) -> None:
    t.shell("touch $KTEST_FAKE_NODE/down; (sleep 2; echo boot-cold > $KTEST_FAKE_NODE/boot_id; rm -f $KTEST_FAKE_NODE/down) > /dev/null 2>&1 &", check=True)


@action
def name_with(t: Test, node: Node, suffix: str) -> str:
    return node.name + suffix


@action(reboots=True)
def unreachable_bmc(t: Test, node: Node) -> None:
    raise RuntimeError("BMC unreachable")


@action(reboots=True, timeout="5s")
def never_down(t: Test, node: Node) -> None:
    t.shell("true")
