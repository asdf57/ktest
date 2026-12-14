import os
import pathlib
import tempfile
import unittest
from typing import override

from ktest_api.engine.site import Site, SiteError

from ktest.engine.site import InitOptions, Settings, load, render


class SiteFileTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.dir = self.enterContext(tempfile.TemporaryDirectory())
        os.environ.pop("KUBECONFIG", None)

    def load(self, text: str, inventory: str = "ansible: {inventory: hosts.yaml}\n") -> tuple[Site, Settings]:
        pathlib.Path(self.dir, "hosts.yaml").write_text("all:\n  hosts:\n    a:\n", encoding="utf-8")
        path = pathlib.Path(self.dir, "site.yaml")
        path.write_text(text + inventory, encoding="utf-8")
        return load(str(path))

    def test_the_inventory_is_required(self) -> None:
        with self.assertRaisesRegex(SiteError, "no Ansible inventory.*ktest init --from-ansible-inventory"):
            self.load("kubeconfig: k\n", inventory="")

    def test_defaults_and_paths_relative_to_the_site_file(self) -> None:
        site, s = self.load("kubeconfig: k\n")
        self.assertEqual(site.kubeconfig, os.path.join(self.dir, "k"))
        self.assertEqual(s.results.dir, os.path.join(self.dir, "runs"))

    def test_mistakes_are_rejected(self) -> None:
        for text, message in (
            ("kubeconfig: k\nconfirm_reboot: true\n", "confirm_reboot"),
            ("kubeconfig: k\nhealth: [x.py]\n", "health"),
            ("kubeconfig: k\nresults: {path: x}\n", "path"),
            ("kubeconfig: k\nbogus: 1\n", "bogus"),
            ("kubeconfig: k\nkubeconfig: j\n", "given twice"),
        ):
            with self.subTest(text), self.assertRaisesRegex(SiteError, message):
                self.load(text)

    def test_what_init_writes_loads_again(self) -> None:
        hosts = os.path.join(self.dir, "hosts.yaml")
        pathlib.Path(hosts).write_text("all:\n  hosts:\n    a:\n", encoding="utf-8")
        opts = InitOptions(kubeconfig="/k", user="u", identity="/id", inventory=hosts)  # as the init command makes it
        site, s = self.load(render(opts), inventory="")
        self.assertEqual((site.ssh.user, site.ssh.become), ("u", "sudo"))
        self.assertTrue(s.results.dir.endswith("runs"))


if __name__ == "__main__":
    unittest.main()
