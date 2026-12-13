"""Fake nodes and a fake API server to run real tests in the unit tests.

The nodes are state directories. fake/ssh (first on PATH) runs their commands on this machine. The API
server answers the one call that a run makes at the start (list the nodes) with an empty list."""

import http.server
import json
import os
import pathlib
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass
from typing import override

from ktest_api import Json
from ktest_api._json import get_dict, get_str, loads

FAKE_SSH = pathlib.Path(__file__).with_name("ssh")

RESOURCES = {
    "kind":
    "APIResourceList",
    "groupVersion":
    "v1",
    "resources": [
        {
            "name": "nodes",
            "kind": "Node",
            "namespaced": False,
            "verbs": ["list"]
        },
        {
            "name": "pods",
            "kind": "Pod",
            "namespaced": True,
            "verbs": ["list"]
        },
        {
            "name": "events",
            "kind": "Event",
            "namespaced": True,
            "verbs": ["list"]
        },
    ]
}


class _API(http.server.BaseHTTPRequestHandler):
    """An empty cluster: no nodes, no pods, no events."""

    def do_GET(self) -> None:
        body = json.dumps(RESOURCES if self.path.split("?")[0] == "/api/v1" else {"items": []}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @override
    def log_message(self, format: str, *args: object) -> None:
        pass


@dataclass
class Run:
    code: int
    output: str
    dir: pathlib.Path

    def verdicts(self) -> Json:
        return Json(get_dict(loads((self.dir / "verdicts.json").read_text())))

    def checks(self) -> dict[str, str]:
        """The verdict of each check, by check name."""
        return {c.str("name"): c.str("verdict") for c in self.verdicts().objs("checks")}

    def timeline(self) -> list[str]:
        return [get_str(loads(line), "name") for line in (self.dir / "timeline.jsonl").read_text().splitlines()]


class Cluster:
    """Two fake nodes, a and b, in `root`."""

    def __init__(self, root: str) -> None:
        self.root = pathlib.Path(root)
        self.api = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _API)
        threading.Thread(target=self.api.serve_forever, daemon=True).start()
        (self.root / "bin").mkdir()
        shutil.copy(FAKE_SSH, self.root / "bin" / "ssh")
        for node in ("a", "b"):
            (self.root / "nodes" / node).mkdir(parents=True)
            (self.root / "nodes" / node / "boot_id").write_text("boot-1\n")
        port = self.api.server_address[1]
        (self.root / "kubeconfig").write_text(
            json.dumps({
                "apiVersion": "v1",
                "kind": "Config",
                "current-context": "fake",
                "clusters": [{
                    "name": "fake",
                    "cluster": {
                        "server": f"http://127.0.0.1:{port}"
                    }
                }],
                "users": [{
                    "name": "fake",
                    "user": {
                        "token": "x"
                    }
                }],
                "contexts": [{
                    "name": "fake",
                    "context": {
                        "cluster": "fake",
                        "user": "fake"
                    }
                }],
            }))
        site = "kubeconfig: kubeconfig\ndiscover: false\nnodes: [{name: a, address: a}, {name: b, address: b}]\n"
        (self.root / "site.yaml").write_text(site)

    def close(self) -> None:
        self.api.shutdown()
        self.api.server_close()

    def node_file(self, node: str, name: str) -> pathlib.Path:
        return self.root / "nodes" / node / name

    def env(self) -> dict[str, str]:
        """The environment that makes ssh the fake one."""
        return {"PATH": f"{self.root / 'bin'}:{os.environ['PATH']}", "KTEST_FAKE_NODES": str(self.root / "nodes")}

    def start(self, scenario: str, *flags: str) -> subprocess.Popen[str]:
        """Start `ktest run` with --yes for a test that is given as source."""
        path = self.root / "scenario.py"
        path.write_text(scenario, encoding="utf-8")
        args = [sys.executable, "-m", "ktest.engine", "run", str(path), "--site", str(self.root / "site.yaml"), "--yes"]
        return subprocess.Popen([*args, *flags],
                                stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT,
                                text=True,
                                env=dict(os.environ, **self.env()),
                                stdin=subprocess.DEVNULL)

    def finish(self, proc: subprocess.Popen[str]) -> Run:
        """Wait for a run that start() started."""
        output, _ = proc.communicate(timeout=120)
        return Run(proc.returncode, output, (self.root / "runs" / "latest").resolve())

    def run(self, scenario: str, *flags: str) -> Run:
        """Run `ktest run` with --yes for a test that is given as source."""
        return self.finish(self.start(scenario, *flags))
