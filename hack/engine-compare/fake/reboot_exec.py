"""A reboot through the exec backend, then one whose command fails."""

from ktest import Test, scenario


@scenario(requires=["node.reboot"])
def reboot_exec(t: Test) -> None:
    boot = t.node("a").reboot(timeout="30s")
    t.check("exec backend rebooted", boot.new_boot_id == "boot-exec", evidence={"old": boot.old_boot_id, "new": boot.new_boot_id})
