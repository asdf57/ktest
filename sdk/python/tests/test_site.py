import os
import pathlib
import tempfile
import unittest
from typing import override

import ktest_api

from ktest.engine.site import InitOptions, Site, SiteError, load, platform_keywords, render


class SiteFileTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.dir = self.enterContext(tempfile.TemporaryDirectory())
        os.environ.pop("KUBECONFIG", None)

    def load(self, text: str, inventory: str = "ansible: {inventory: hosts.yaml}\n") -> Site:
        pathlib.Path(self.dir, "hosts.yaml").write_text("all:\n  hosts:\n    a:\n", encoding="utf-8")
        path = pathlib.Path(self.dir, "site.yaml")
        path.write_text(text + inventory, encoding="utf-8")
        return load(str(path))

    def test_the_inventory_is_required(self) -> None:
        with self.assertRaisesRegex(SiteError, "no Ansible inventory.*ktest init --from-ansible-inventory"):
            self.load("kubeconfig: k\n", inventory="")

    def test_defaults_and_paths_relative_to_the_site_file(self) -> None:
        s = self.load("kubeconfig: k\nssh: {identity: ~/.ssh/id_ed25519}\n")
        self.assertEqual(s.kubeconfig, os.path.join(self.dir, "k"))
        self.assertEqual(s.ansible.inventory, os.path.join(self.dir, "hosts.yaml"))
        self.assertEqual(s.results.dir, os.path.join(self.dir, "runs"))
        self.assertFalse(s.ssh.identity.startswith("~"))
        self.assertFalse(s.ssh.strict_host_keys)

    def test_mistakes_are_rejected(self) -> None:
        for text, message in (
            ("ssh: {user: x}\n", "kubeconfig is required"),
            ("kubeconfig: k\nconfirm_reboot: true\n", "confirm_reboot"),
            ("kubeconfig: k\nhealth: [x.py]\n", "health"),
            ("kubeconfig: k\nresults: {path: x}\n", "path"),
            ("kubeconfig: k\nbogus: 1\n", "bogus"),
            ("kubeconfig: k\nkubeconfig: j\n", "given twice"),
            ("kubeconfig: k\nssh: {strict_host_keys: maybe}\n", "true or false"),
            ("kubeconfig: k\nssh: {become: sudo}\n", "become"),
            ("kubeconfig: k\nnodes: [{name: a}]\n", "nodes"),
            ("kubeconfig: k\ndiscover: true\n", "discover"),
        ):
            with self.subTest(text), self.assertRaisesRegex(SiteError, message):
                self.load(text)

    def test_ssh_settings_become_platform_keywords(self) -> None:
        s = self.load("kubeconfig: k\nkube_context: ro\nssh: {user: u, proxy_jump: bastion, connect_timeout: 5}\n")
        kw = platform_keywords(s)
        self.assertEqual((kw["user"], kw["context"], kw["ssh_key"]), ("u", "ro", None))
        self.assertEqual(kw["share_connections"], ktest_api.SharedConnectionConfig())
        self.assertEqual(
            kw["ssh_options"],
            ["ProxyJump=bastion", "ConnectTimeout=5", "StrictHostKeyChecking=no", "UserKnownHostsFile=/dev/null"],
        )

    def test_strict_host_keys_check_against_known_hosts(self) -> None:
        kw = platform_keywords(self.load("kubeconfig: k\nssh: {strict_host_keys: true}\n"))
        self.assertEqual(kw["ssh_options"], ["StrictHostKeyChecking=yes"])
        kw = platform_keywords(self.load("kubeconfig: k\nssh: {strict_host_keys: true, known_hosts: kh}\n"))
        self.assertEqual(
            kw["ssh_options"], ["StrictHostKeyChecking=yes", "UserKnownHostsFile=" + os.path.join(self.dir, "kh")]
        )

    def test_what_init_writes_loads_again(self) -> None:
        hosts = os.path.join(self.dir, "hosts.yaml")
        pathlib.Path(hosts).write_text("all:\n  hosts:\n    a:\n", encoding="utf-8")
        opts = InitOptions(kubeconfig="/k", user="u", identity="/id", inventory=hosts)  # as the init command makes it
        s = self.load(render(opts), inventory="")
        self.assertEqual((s.ssh.user, s.ssh.identity, s.ansible.inventory), ("u", "/id", hosts))
        self.assertTrue(s.results.dir.endswith("runs"))


if __name__ == "__main__":
    unittest.main()
