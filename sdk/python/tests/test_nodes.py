import threading
import unittest
from typing import Any, override
from unittest import mock

from ktest import Json
from ktest._api import Node, Nodes, Test, _actions, action

NODES = [
    {"name": "cp1", "address": "10.0.0.1", "in_cluster": True},
    {"name": "w1", "address": "10.0.0.3", "in_cluster": True},
    {"name": "cp2", "address": "10.0.0.2", "in_cluster": True},
    {"name": "extra", "address": "10.0.0.9", "in_cluster": False},  # not in the inventory
]
# What inventory.get returns (internal/backend/ansible/testdata, trimmed).
INVENTORY = {
    "hosts": {
        "cp1": {"groups": ["k8s", "k8s_coordinators"], "hostvars": {"ansible_host": "10.0.0.1", "api_port": 6443, "site_name": "lab"}},
        "cp2": {"groups": ["k8s", "k8s_coordinators"], "hostvars": {"ansible_host": "10.0.0.2", "api_port": 6443, "etcd_member": True}},
        "w1": {"groups": ["k8s", "k8s_workers"], "hostvars": {"ansible_host": "10.0.0.3"}},
    },
    "groups": {"all": {"site_name": "lab"}, "k8s": {"k8s_version": "1.31"}, "k8s_coordinators": {"api_port": 6443}, "k8s_workers": {}},
}


class NodesTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.calls: list[str] = []

        def fake(method, **params):
            self.calls.append(method)
            return {"nodes.list": NODES, "inventory.get": INVENTORY}[method]

        # The SDK's engine seam (what KtestClient uses), so call() and call_obj() both go through fake.
        patcher = mock.patch("ktest._rpc.direct", lambda method, params: {"result": fake(method, **params)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.test = Test(Json({"run_id": "r", "run_label": "l", "run_dir": "/tmp", "params": {}, "dry_run": False}))
        self.nodes = self.test.nodes

    def test_vars(self):
        cp2 = self.nodes[2]
        self.assertEqual(cp2.groups, ["k8s", "k8s_coordinators"])
        self.assertTrue(cp2.hostvars["etcd_member"])
        self.assertEqual(cp2.groupvars["k8s_coordinators"]["api_port"], 6443)
        self.assertEqual(set(cp2.groupvars), {"all", "k8s", "k8s_coordinators"})
        cp2.hostvars["etcd_member"] = False  # a copy: the run's inventory stays as read
        self.assertTrue(cp2.hostvars["etcd_member"])
        self.assertEqual(self.calls.count("inventory.get"), 1)

    def test_node_not_in_inventory(self):
        extra = self.nodes.get("extra")
        self.assertEqual(extra.groups, [])
        self.assertEqual(set(extra.groupvars), {"all"})
        with self.assertRaises(KeyError):
            extra.hostvars

    def test_filter_by_group(self):
        self.assertEqual([n.name for n in self.nodes.filter_by_group("k8s_coordinators")], ["cp1", "cp2"])  # site order
        self.assertEqual([n.name for n in self.nodes.filter_by_group("k8s")], ["cp1", "w1", "cp2"])
        self.assertEqual([n.name for n in self.nodes.filter_by_group("all")], ["cp1", "w1", "cp2"])
        self.assertEqual(self.nodes.filter_by_group("k8s_coordinators")[0].name, "cp1")
        with self.assertRaisesRegex(KeyError, "k8s_coordinators"):  # a typo lists the real groups
            self.nodes.filter_by_group("k8s_coordinator")

    def test_run_is_concurrent_and_ordered(self):
        barrier = threading.Barrier(len(NODES), timeout=5)  # only passes if all run at once

        def fn(node):
            barrier.wait()
            return node.name

        self.assertEqual(self.nodes.run(fn), ["cp1", "w1", "cp2", "extra"])
        self.assertEqual(self.nodes.filter_by_group("k8s_workers").run(lambda n: n.address), ["10.0.0.3"])

    def test_run_waits_for_all_then_raises_the_first_failure(self):
        finished = []

        def fn(node):
            if node.name in ("w1", "extra"):
                raise RuntimeError(node.name)
            finished.append(node.name)

        with self.assertRaises(RuntimeError) as ctx:
            self.nodes.run(fn)
        self.assertEqual(str(ctx.exception), "w1")
        self.assertIn("failed on 2 of 4 nodes: w1, extra", ctx.exception.__notes__[0])
        self.assertEqual(sorted(finished), ["cp1", "cp2"])


class ActionTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

        def fake(method, **params):
            self.calls.append((method, params))
            if method == "nodes.list":
                return NODES
            if method == "node.reboot.end":
                return {"node": params["node"], "old_boot_id": "b1", "new_boot_id": "b2"}
            return {}

        # The SDK's engine seam (what KtestClient uses), so call() and call_obj() both go through fake.
        patcher = mock.patch("ktest._rpc.direct", lambda method, params: {"result": fake(method, **params)})
        patcher.start()
        self.addCleanup(patcher.stop)
        saved = dict(_actions)
        self.addCleanup(lambda: (_actions.clear(), _actions.update(saved)))
        self.test = Test(Json({"run_id": "r", "run_label": "l", "run_dir": "/tmp", "params": {}, "dry_run": False}))

    def test_node_calls_the_site_action(self):
        @action
        def bmc_name(t: Test, node: Node, suffix: str) -> str:
            self.assertIs(t, self.test)
            return node.name + suffix

        self.assertEqual(self.test.node("w1").action("bmc_name", "-bmc"), "w1-bmc")
        self.assertEqual(self.test.nodes.run(lambda n: n.action("bmc_name", "")), ["cp1", "w1", "cp2", "extra"])

    def test_reboot_action_waits_for_the_new_boot(self):
        @action(reboots=True, timeout="5m")
        def cold_boot(t, node):
            self.calls.append(("cold_boot", {}))

        boot = self.test.node("w1").reboot(via="cold_boot")
        self.assertEqual(boot.new_boot_id, "b2")
        self.assertEqual([c[0] for c in self.calls[-3:]], ["node.reboot.begin", "cold_boot", "node.reboot.end"])
        self.assertEqual(self.calls[-3][1], {"node": "w1", "via": "cold_boot", "timeout": "5m"})

    def test_failed_reboot_action_ends_the_reboot_and_raises(self):
        @action(reboots=True)
        def cold_boot(t, node):
            raise OSError("BMC unreachable")

        with self.assertRaisesRegex(OSError, "BMC unreachable"):
            self.test.node("w1").reboot(via="cold_boot")
        self.assertEqual(self.calls[-1], ("node.reboot.end", {"node": "w1", "error": "OSError: BMC unreachable"}))

    def test_unknown_action_lists_the_known_ones(self):
        action(lambda t, node: None, name="reprovision")
        with self.assertRaisesRegex(LookupError, "'reprovison'.*reprovision"):
            self.test.node("w1").action("reprovison")

    def test_reboot_and_plain_actions_are_not_mixed_up(self):
        action(lambda t, node: None, name="reprovision", reboots=True)
        action(lambda t, node: "x", name="bmc")
        with self.assertRaisesRegex(TypeError, "reboot\\(via='reprovision'\\)"):
            self.test.node("w1").action("reprovision")
        with self.assertRaisesRegex(TypeError, "action\\('bmc'\\)"):
            self.test.node("w1").reboot(via="bmc")


if __name__ == "__main__":
    unittest.main()
