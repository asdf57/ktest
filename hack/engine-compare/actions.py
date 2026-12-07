from ktest import Node, Test, action


@action
def bmc_address(t: Test, node: Node) -> str:
    return str(node.hostvars.get("bmc_address", "none"))


@action
def kernel(t: Test, node: Node) -> str:
    return node.read("uname -r", sudo=False, check=True).stdout.strip()


@action(reboots=True, timeout="30s")
def broken_power_cycle(t: Test, node: Node) -> None:
    t.shell("echo 'BMC says no' >&2; exit 4", check=True)
