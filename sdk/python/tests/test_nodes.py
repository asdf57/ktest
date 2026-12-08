import pathlib
import subprocess
import tempfile
import threading
import unittest
from typing import override

from _fake import SDKTestCase

from ktest import CommandFailed, KtestError, Node

NODES = [
    {"name": "cp1", "address": "10.0.0.1", "in_cluster": True},
    {"name": "w1", "address": "10.0.0.3", "in_cluster": True},
    {"name": "cp2", "address": "10.0.0.2", "in_cluster": True},
    {"name": "extra", "address": "10.0.0.9", "in_cluster": False},  # not in the inventory
]
INVENTORY = {
    "hosts": {
        "cp1": {"groups": ["k8s", "k8s_coordinators"], "hostvars": {"api_port": 6443}},
        "cp2": {"groups": ["k8s", "k8s_coordinators"], "hostvars": {"api_port": 6443, "etcd_member": True}},
        "w1": {"groups": ["k8s", "k8s_workers"], "hostvars": {}},
    },
    "groups": {"all": {"site_name": "lab"}, "k8s": {"k8s_version": "1.31"}, "k8s_coordinators": {"api_port": 6443}, "k8s_workers": {}},
}


class NodesTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("nodes.list", NODES)
        self.answer("inventory.get", INVENTORY)

    def test_nodes_in_site_order(self) -> None:
        self.assertEqual([n.name for n in self.t.nodes], ["cp1", "w1", "cp2", "extra"])
        self.assertEqual(self.t.node("w1").address, "10.0.0.3")
        self.assertEqual([n.name for n in self.t.nodes.others("w1")], ["cp1", "cp2", "extra"])

    def test_unknown_node_names_the_known_ones(self) -> None:
        with self.assertRaisesRegex(KeyError, "w2.*cp1"):
            self.t.node("w2")

    def test_groups_and_vars_from_the_inventory(self) -> None:
        cp2 = self.t.node("cp2")
        self.assertEqual(cp2.groups, ["k8s", "k8s_coordinators"])
        self.assertTrue(cp2.hostvars.bool("etcd_member"))
        self.assertEqual(cp2.groupvars["k8s_coordinators"]["api_port"], 6443)
        self.assertEqual(set(cp2.groupvars), {"all", "k8s", "k8s_coordinators"})

    def test_inventory_is_read_once_and_vars_are_copies(self) -> None:
        cp2 = self.t.node("cp2")
        cp2.hostvars["etcd_member"] = False
        self.assertTrue(cp2.hostvars.bool("etcd_member"))
        self.assertEqual(self.methods().count("inventory.get"), 1)

    def test_node_missing_from_the_inventory(self) -> None:
        extra = self.t.node("extra")
        self.assertEqual(extra.groups, [])
        with self.assertRaises(KeyError):
            extra.hostvars

    def test_filter_by_group_keeps_site_order(self) -> None:
        self.assertEqual([n.name for n in self.t.nodes.filter_by_group("k8s_coordinators")], ["cp1", "cp2"])
        self.assertEqual([n.name for n in self.t.nodes.filter_by_group("all")], ["cp1", "w1", "cp2"])

    def test_filter_by_a_mistyped_group_lists_the_real_ones(self) -> None:
        with self.assertRaisesRegex(KeyError, "k8s_coordinators"):
            self.t.nodes.filter_by_group("k8s_coordinator")

    def test_run_is_concurrent_and_keeps_node_order(self) -> None:
        all_started = threading.Barrier(len(NODES), timeout=5)  # only passes if every node runs at once

        def fn(node: Node) -> str:
            all_started.wait()
            return node.name

        self.assertEqual(self.t.nodes.run(fn), ["cp1", "w1", "cp2", "extra"])

    def test_run_finishes_every_node_then_raises_the_first_failure(self) -> None:
        finished: list[str] = []

        def fn(node: Node) -> None:
            if node.name in ("w1", "extra"):
                raise RuntimeError(node.name)
            finished.append(node.name)

        with self.assertRaises(RuntimeError) as raised:
            self.t.nodes.run(fn)
        self.assertEqual(str(raised.exception), "w1")
        self.assertIn("failed on 2 of 4 nodes: w1, extra", raised.exception.__notes__[0])
        self.assertEqual(sorted(finished), ["cp1", "cp2"])


class NodeCommandTest(SDKTestCase):
    """The node is this machine: its commands run here with sh, on files in a temp dir."""

    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("nodes.list", NODES)

        def run(node: str, cmd: str, **_: object) -> dict[str, object]:
            done = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, check=False)
            return {"rc": done.returncode, "stdout": done.stdout, "stderr": done.stderr}

        self.answer("node.exec", run)
        self.dir = self.enterContext(tempfile.TemporaryDirectory())
        pathlib.Path(self.dir, "hostname").write_text("w1\n")
        pathlib.Path(self.dir, "empty").touch()
        self.node = self.t.node("w1")

    def test_file_content_or_none(self) -> None:
        self.assertEqual(self.node.file(f"{self.dir}/hostname"), "w1\n")
        self.assertEqual(self.node.file(f"{self.dir}/empty"), "")
        self.assertIsNone(self.node.file(f"{self.dir}/nope"))

    def test_has_file(self) -> None:
        self.assertTrue(self.node.has_file(f"{self.dir}/empty"))
        self.assertTrue(self.node.has_file(self.dir))
        self.assertFalse(self.node.has_file(f"{self.dir}/nope"))

    def test_read_is_marked_readonly_and_exec_sends_its_undo(self) -> None:
        self.node.read("true")
        self.assertTrue(self.calls[-1][1]["readonly"])
        self.node.exec("true", undo="rm -f /run/x")
        self.assertEqual(self.calls[-1][1]["undo"], "rm -f /run/x")
        self.assertFalse(self.calls[-1][1].get("readonly"))

    def test_exec_raises_when_the_command_fails_and_read_does_not(self) -> None:
        self.assertEqual(self.node.read("exit 4").rc, 4)
        with self.assertRaises(CommandFailed):
            self.node.exec("exit 4")

    def test_reachable_is_false_when_the_node_is_down(self) -> None:
        self.assertTrue(self.node.reachable())

        def down(**_: object) -> None:
            raise KtestError(1, "ssh: connect to host w1: Connection refused", None)

        self.answer("node.exec", down)
        self.assertFalse(self.node.reachable())


if __name__ == "__main__":
    unittest.main()
