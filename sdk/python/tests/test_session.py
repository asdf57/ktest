"""KtestClient against the fake nodes (fake/cluster.py), in this process."""

import contextlib
import io
import os
import tempfile
import unittest
from typing import override
from unittest import mock

from fake.cluster import Cluster

from ktest import KtestClient


class SessionTest(unittest.TestCase):
    maxDiff = None

    @override
    def setUp(self) -> None:
        self.cluster = Cluster(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self.cluster.close)
        self.enterContext(mock.patch.dict(os.environ, self.cluster.env()))
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(tempfile, "tempdir", self.tmp))

    def session(self) -> KtestClient:
        return KtestClient(site=str(self.cluster.root / "site.yaml"), yes=True)

    def test_quiet_undone_and_no_files_left(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), self.session() as api:
            api.node("a").run("touch $KTEST_FAKE_NODE/marker", undo="rm -f $KTEST_FAKE_NODE/marker")
            self.assertTrue(self.cluster.node_file("a", "marker").exists())
        self.assertEqual(api.status, "passed")
        self.assertFalse(self.cluster.node_file("a", "marker").exists())
        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))
        self.assertEqual(os.listdir(self.tmp), [])
        self.assertFalse((self.cluster.root / "runs").exists())

    def test_incomplete_cleanup_keeps_the_state_dir(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.session() as api:
            api.node("a").run("true", undo="exit 1")
        self.assertEqual(api.status, "cleanup-incomplete")
        [state] = os.listdir(self.tmp)
        self.assertIn(f"ktest recover {os.path.join(self.tmp, state)}", stderr.getvalue())
        self.assertTrue(os.path.exists(os.path.join(self.tmp, state, "undo.jsonl")))


if __name__ == "__main__":
    unittest.main()
