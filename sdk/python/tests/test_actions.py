import unittest
from typing import override

from _fake import SDKTestCase
from test_nodes import NODES

from ktest import Node, Test, action
from ktest._api import _actions


class ActionTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("nodes.list", NODES)
        self.answer("node.reboot.end", lambda node, **_: {"node": node, "old_boot_id": "b1", "new_boot_id": "b2"})
        saved = dict(_actions)
        self.addCleanup(lambda: (_actions.clear(), _actions.update(saved)))

    def test_action_gets_the_test_and_node_and_returns_its_value(self) -> None:
        @action
        def bmc_name(t: Test, node: Node, suffix: str) -> str:
            self.assertIs(t, self.t)
            return node.name + suffix

        self.assertEqual(self.t.node("w1").action("bmc_name", "-bmc"), "w1-bmc")

    def test_reboot_via_an_action_is_wrapped_in_begin_and_end(self) -> None:
        @action(reboots=True, timeout="5m")
        def cold_boot(t: Test, node: Node) -> None:
            self.calls.append(("cold_boot", {}))

        boot = self.t.node("w1").reboot(via="cold_boot")
        self.assertEqual(boot.new_boot_id, "b2")
        self.assertEqual(self.methods()[-3:], ["node.reboot.begin", "cold_boot", "node.reboot.end"])
        self.assertEqual(self.calls[-3][1], {"node": "w1", "via": "cold_boot", "timeout": "5m"})

    def test_a_failing_reboot_action_still_ends_the_reboot(self) -> None:
        @action(reboots=True)
        def cold_boot(t: Test, node: Node) -> None:
            raise OSError("BMC unreachable")

        with self.assertRaisesRegex(OSError, "BMC unreachable"):
            self.t.node("w1").reboot(via="cold_boot")
        self.assertEqual(self.calls[-1], ("node.reboot.end", {"node": "w1", "error": "OSError: BMC unreachable"}))

    def test_a_mistyped_action_lists_the_known_ones(self) -> None:
        action(lambda t, node: None, name="reprovision")
        with self.assertRaisesRegex(LookupError, "'reprovison'.*reprovision"):
            self.t.node("w1").action("reprovison")

    def test_reboot_actions_and_plain_actions_are_not_mixed_up(self) -> None:
        action(lambda t, node: None, name="reprovision", reboots=True)
        action(lambda t, node: "x", name="bmc")
        with self.assertRaisesRegex(TypeError, r"reboot\(via='reprovision'\)"):
            self.t.node("w1").action("reprovision")
        with self.assertRaisesRegex(TypeError, r"action\('bmc'\)"):
            self.t.node("w1").reboot(via="bmc")


if __name__ == "__main__":
    unittest.main()
