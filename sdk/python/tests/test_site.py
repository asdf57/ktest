import os
import pathlib
import tempfile
import unittest
from typing import override
from unittest import mock

from ktest_api.engine.engine import Env
from ktest_api.engine.site import SiteError, load

from ktest.engine.site import KEYS, InitOptions, render, settings


class SettingsTest(unittest.TestCase):

    @override
    def setUp(self) -> None:
        self.dir = self.enterContext(tempfile.TemporaryDirectory())
        os.environ.pop("KUBECONFIG", None)

    def env(self, text: str) -> Env:
        path = pathlib.Path(self.dir, "site.yaml")
        path.write_text(text, encoding="utf-8")
        site, kept = load(str(path), KEYS)
        return Env(site, mock.Mock(), mock.Mock(), [], kept)

    def test_defaults_and_paths_relative_to_the_site_file(self) -> None:
        s = settings(self.env("kubeconfig: k\nhealth: [health.py]\n"))
        self.assertTrue(s.confirm_reboot)
        self.assertEqual(s.results.dir, os.path.join(self.dir, "runs"))
        self.assertEqual(s.health, [os.path.join(self.dir, "health.py")])

    def test_mistakes_are_rejected(self) -> None:
        for text, message in (("kubeconfig: k\nconfirm_reboot: maybe\n", "true or false"),
                              ("kubeconfig: k\nresults: {path: x}\n", "path")):
            with self.subTest(text), self.assertRaisesRegex(SiteError, message):
                settings(self.env(text))

    def test_what_init_writes_loads_again(self) -> None:
        opts = InitOptions()
        opts.kubeconfig, opts.user, opts.identity = "/k", "u", "/id"
        env = self.env(render(opts))
        self.assertEqual((env.site.ssh.user, env.site.ssh.become), ("u", "sudo"))
        self.assertTrue(settings(env).confirm_reboot)


if __name__ == "__main__":
    unittest.main()
