"""Reboots over ssh and by site actions, guards, and a reboot that times out."""

from ktest import GuardRefused, Test, scenario


@scenario(requires=["node.exec", "node.reboot"])
def fake_reboot(t: Test) -> None:
    a, b = t.node("a"), t.node("b")
    before = a.boot_id()
    a.exec("touch $KTEST_FAKE_NODE/marker", undo="rm -f $KTEST_FAKE_NODE/marker")
    boot = a.reboot(timeout="60s")
    t.check("boot ID changed", boot.old_boot_id == before and boot.new_boot_id != before, evidence={"old": boot.old_boot_id, "new": boot.new_boot_id})
    t.check("node answers after the reboot", a.read("cat /proc/sys/kernel/random/boot_id").stdout.strip() == boot.new_boot_id)
    try:
        b.reboot(timeout="60s")
        t.check("max_disrupted refuses a second node", False)
    except GuardRefused as e:
        t.check("max_disrupted refuses a second node", "max_disrupted" in str(e))
        t.log(f"guard: {e}")
    cold = a.reboot(via="power_cycle")
    t.check("a reboot action waits for the new boot", cold.old_boot_id == boot.new_boot_id and cold.new_boot_id == "boot-cold")
    t.check("an action returns its value", a.action("name_with", "-x") == "a-x")
    try:
        a.reboot(via="unreachable_bmc")
    except RuntimeError as e:
        t.log(f"failed action: {e}")
    try:
        a.reboot(via="never_down")
    except Exception as e:
        t.log(f"timeout: {type(e).__name__}: {e}")
    a.collect("hello.txt", "echo hello")
