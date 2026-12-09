"""Node extensions (ktest.ext): the OSB example against a local HTTP server."""

import http.server
import json
import os
import threading
import unittest
from typing import override
from unittest import mock

from _fake import SDKTestCase

from ktest.engine.site import Node as SiteNode
from ktest.ext.osb import Osb

NODES = [SiteNode("w1", "10.0.0.1", in_cluster=True)]


class _OSB(http.server.BaseHTTPRequestHandler):

    def do_GET(self) -> None:
        body = json.dumps({"lom": "10.0.40.12", "path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @override
    def log_message(self, format: str, *args: object) -> None:  # pylint: disable=redefined-builtin
        pass


class OsbTest(SDKTestCase):

    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OSB)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}"
        self.enterContext(mock.patch.dict(os.environ, {"KTEST_OSB_URL": url}))

    def test_entry_is_parsed(self) -> None:
        entry = Osb(self.t.node("w1")).entry()
        self.assertEqual(entry.lom, "10.0.40.12")
        self.assertEqual(entry.raw.str("path"), "/nodes/w1")


if __name__ == "__main__":
    unittest.main()
