import json
import os
import pathlib
import tempfile
import unittest
from typing import override

from ktest.engine.ansible import parse_inventory
from ktest.engine.site import Discovered, InitOptions, Site, SiteError, load, render, resolve, ssh_options


class SiteFileTest(unittest.TestCase):

    @override
    def setUp(self) -> None:
        self.dir = self.enterContext(tempfile.TemporaryDirectory())
        os.environ.pop("KUBECONFIG", None)

    def site(self, text: str) -> str:
        path = pathlib.Path(self.dir, "site.yaml")
        path.write_text(text, encoding="utf-8")
        return str(path)

    def test_defaults_and_paths_relative_to_the_site_file(self) -> None:
        s = load(self.site("kubeconfig: kube.yaml\nssh: {identity: ~/.ssh/id_ed25519}\n"))
        self.assertEqual(s.kubeconfig, os.path.join(self.dir, "kube.yaml"))
        self.assertFalse(s.ssh.identity.startswith("~"))
        self.assertTrue(s.confirm_reboot)
        self.assertEqual(s.results.dir, os.path.join(self.dir, "runs"))

    def test_mistakes_are_rejected(self) -> None:
        for text, message in (("ssh: {user: x}\n", "kubeconfig is required"), ("kubeconfig: k\nbogus: 1\n", "bogus"),
                              ("kubeconfig: k\nconfirm_reboot: maybe\n",
                               "true or false"), ("kubeconfig: k\nnodes: [{name: a, address: x}, {name: a}]\n",
                                                  "listed twice"), ("kubeconfig: k\nssh: {become: doas}\n", "become"),
                              ("kubeconfig: k\nguards: {max_disrupted: 2}\n",
                               "guards"), ("kubeconfig: k\nkubeconfig: j\n",
                                           "kubeconfig"), ("kubeconfig: k\nreboot: ./x.sh\n", "reboot")):
            with self.subTest(text), self.assertRaisesRegex(SiteError, message):
                load(self.site(text))

    def test_what_init_writes_loads_again(self) -> None:
        opts = InitOptions()
        opts.kubeconfig, opts.user, opts.identity = "/k", "u", "/id"
        s = load(self.site(render(opts)))
        self.assertEqual((s.ssh.user, s.ssh.become), ("u", "sudo"))


class ResolveTest(unittest.TestCase):

    def load(self, text: str) -> Site:
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d, "site.yaml")
            path.write_text(text, encoding="utf-8")
            return load(str(path))

    def test_discovered_nodes_with_site_overrides(self) -> None:
        s = self.load("kubeconfig: k\nssh: {user: keiichi}\nnodes:\n"
                      "  - {name: zima, address: 10.0.0.9, user: root}\n  - {name: outside, address: 10.0.0.50}\n")
        nodes, warnings = resolve(s, [Discovered("beelink", "10.0.0.8"), Discovered("zima", "10.0.0.99")])
        by_name = {n.name: n for n in nodes}
        self.assertEqual((by_name["beelink"].address, by_name["beelink"].user), ("10.0.0.8", "keiichi"))
        self.assertEqual((by_name["zima"].address, by_name["zima"].user), ("10.0.0.9", "root"))
        self.assertFalse(by_name["outside"].in_cluster)
        self.assertEqual(len(warnings), 1)

    def test_without_discovery_only_the_listed_nodes(self) -> None:
        s = self.load("kubeconfig: k\ndiscover: false\nnodes: [{name: a, address: 1.2.3.4}]\n")
        nodes, _ = resolve(s, [Discovered("a", "9.9.9.9"), Discovered("b", "9.9.9.8")])
        self.assertEqual([(n.name, n.address, n.in_cluster) for n in nodes], [("a", "1.2.3.4", True)])

    def test_a_node_without_an_address_is_an_error(self) -> None:
        s = self.load("kubeconfig: k\nnodes: [{name: ghost}]\n")
        with self.assertRaisesRegex(SiteError, "ghost has no address"):
            resolve(s, [])


class AnsibleTest(unittest.TestCase):

    def test_ssh_options_from_ansible_args(self) -> None:
        self.assertEqual(ssh_options('-o HostKeyAlias=server-1 -oUser=x -C -o "ProxyCommand=none"'),
                         ["HostKeyAlias=server-1", "User=x", "ProxyCommand=none"])

    def test_inventory_groups_merged_hostvars_and_own_group_vars(self) -> None:
        listing = {"_meta": {"hostvars": {"cp1": {"api_port": 6443, "site_name": "lab"}, "w1": {"site_name": "lab"}}}}
        export = {
            "all": {
                "children": ["k8s"],
                "vars": {
                    "site_name": "lab"
                }
            },
            "k8s": {
                "children": ["cp", "workers"]
            },
            "cp": {
                "hosts": ["cp1"],
                "vars": {
                    "api_port": 6443
                }
            },
            "workers": {
                "hosts": ["w1"]
            }
        }
        inv = parse_inventory(json.dumps(listing).encode(), json.dumps(export).encode())
        self.assertEqual(inv["hosts"]["cp1"]["groups"], ["cp", "k8s"])
        self.assertEqual(inv["hosts"]["w1"]["groups"], ["k8s", "workers"])
        self.assertEqual(inv["hosts"]["cp1"]["hostvars"]["site_name"], "lab")
        self.assertEqual(inv["groups"]["cp"], {"api_port": 6443})
        self.assertEqual(inv["groups"]["workers"], {})


if __name__ == "__main__":
    unittest.main()
