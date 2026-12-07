import threading
import unittest
from unittest import mock

from ktest._api import Nodes

NODES = [
    {"name": "cp1", "address": "10.0.0.1", "disruptable": False, "in_cluster": True},
    {"name": "w1", "address": "10.0.0.3", "disruptable": True, "in_cluster": True},
    {"name": "cp2", "address": "10.0.0.2", "disruptable": False, "in_cluster": True},
    {"name": "extra", "address": "10.0.0.9", "disruptable": False, "in_cluster": False},  # not in the inventory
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
    def setUp(self):
        self.calls: list[str] = []

        def fake(method, **params):
            self.calls.append(method)
            return {"nodes.list": NODES, "inventory.get": INVENTORY}[method]

        patcher = mock.patch("ktest._api.call", side_effect=fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.nodes = Nodes()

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


if __name__ == "__main__":
    unittest.main()
