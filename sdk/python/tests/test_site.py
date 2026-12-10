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

    def load(self, text: str) -> tuple[Site, Settings]:
        path = pathlib.Path(self.dir, "site.yaml")
        path.write_text(text, encoding="utf-8")
        return load(str(path))

    def test_defaults_and_paths_relative_to_the_site_file(self) -> None:
        site, s = self.load("kubeconfig: k\nhealth: [health.py]\n")
        self.assertEqual(site.kubeconfig, os.path.join(self.dir, "k"))
        self.assertTrue(s.confirm_reboot)
        self.assertEqual(s.results.dir, os.path.join(self.dir, "runs"))
        self.assertEqual(s.health, [os.path.join(self.dir, "health.py")])

    def test_mistakes_are_rejected(self) -> None:
        for text, message in (("kubeconfig: k\nconfirm_reboot: maybe\n", "true or false"),
                              ("kubeconfig: k\nresults: {path: x}\n", "path"), ("kubeconfig: k\nbogus: 1\n", "bogus"),
                              ("kubeconfig: k\nkubeconfig: j\n", "given twice")):
            with self.subTest(text), self.assertRaisesRegex(SiteError, message):
                self.load(text)

    def test_what_init_writes_loads_again(self) -> None:
        opts = InitOptions()
        opts.kubeconfig, opts.user, opts.identity = "/k", "u", "/id"
        site, s = self.load(render(opts))
        self.assertEqual((site.ssh.user, site.ssh.become), ("u", "sudo"))
        self.assertTrue(s.confirm_reboot)


if __name__ == "__main__":
    unittest.main()
