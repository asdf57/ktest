"""Fake nodes and a fake API server to run real tests in the unit tests.

The nodes are state directories. fake/ssh (first on PATH) runs their commands on this machine. The API
server answers each list with an empty list. It has the Node of a node only when the state directory of
the node has the file in_api. The boot ID of that Node is the boot ID of the node."""

import functools
import http.server
import json
import os
import pathlib
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass
from typing import Any, override

FAKE_SSH = pathlib.Path(__file__).with_name("ssh")

RESOURCES = {
    "kind": "APIResourceList",
    "groupVersion": "v1",
    "resources": [
        {"name": "nodes", "kind": "Node", "namespaced": False, "verbs": ["list"]},
        {"name": "pods", "kind": "Pod", "namespaced": True, "verbs": ["list"]},
        {"name": "events", "kind": "Event", "namespaced": True, "verbs": ["list"]},
    ],
}


class _API(http.server.BaseHTTPRequestHandler):
    """A cluster with no pods and no events. A node is in it when its state directory has the file in_api."""

    def __init__(self, nodes: pathlib.Path, *args: Any) -> None:
        self.nodes = nodes  # the state directories of the nodes
        super().__init__(*args)

    def do_GET(self) -> None:
        path = self.path.split("?")[0]
        code, answer = 200, RESOURCES if path == "/api/v1" else {"items": []}
        if path.startswith("/api/v1/nodes/"):
            code, answer = _node(self.nodes / path.removeprefix("/api/v1/nodes/"))
        if path == "/version":
            answer = {"gitVersion": "v1.23.17"}  # a real API server always gives gitVersion
        body = json.dumps(answer).encode()
        self.send_response(code)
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

    def verdicts(self) -> dict[str, Any]:
        return json.loads((self.dir / "verdicts.json").read_text())

    def checks(self) -> dict[str, str]:
        """The verdict of each check, by check name."""
        return {c["name"]: c["verdict"] for c in self.verdicts()["checks"]}

    def timeline(self) -> list[str]:
        return [str(json.loads(line)["name"]) for line in (self.dir / "timeline.jsonl").read_text().splitlines()]


def _node(state: pathlib.Path) -> tuple[int, dict[str, Any]]:
    """The HTTP code and the answer for GET of the Node of the node with this state directory."""
    if not (state / "in_api").exists():
        return 404, {"kind": "Status", "apiVersion": "v1", "status": "Failure", "reason": "NotFound", "code": 404}
    boot_id = (state / "boot_id").read_text().strip()
    return 200, {
        "kind": "Node",
        "apiVersion": "v1",
        "metadata": {"name": state.name},
        "status": {"nodeInfo": {"bootID": boot_id}},
    }


class Cluster:
    """Two fake nodes, a and b, in `root`."""

    def __init__(self, root: str) -> None:
        self.root = pathlib.Path(root)
        self.api = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_API, self.root / "nodes"))
        threading.Thread(target=self.api.serve_forever, daemon=True).start()
        (self.root / "bin").mkdir()
        shutil.copy(FAKE_SSH, self.root / "bin" / "ssh")
        for node in ("a", "b"):
            (self.root / "nodes" / node).mkdir(parents=True)
            (self.root / "nodes" / node / "boot_id").write_text("boot-1\n")
        port = self.api.server_address[1]
        (self.root / "kubeconfig").write_text(
            json.dumps(
                {
                    "apiVersion": "v1",
                    "kind": "Config",
                    "current-context": "fake",
                    "clusters": [{"name": "fake", "cluster": {"server": f"http://127.0.0.1:{port}"}}],
                    "users": [{"name": "fake", "user": {"token": "x"}}],
                    "contexts": [{"name": "fake", "context": {"cluster": "fake", "user": "fake"}}],
                }
            )
        )
        (self.root / "hosts.yaml").write_text("all:\n  hosts:\n    a:\n    b:\n")
        (self.root / "site.yaml").write_text("kubeconfig: kubeconfig\nansible: {inventory: hosts.yaml}\n")

    def close(self) -> None:
        self.api.shutdown()
        self.api.server_close()

    def node_file(self, node: str, name: str) -> pathlib.Path:
        return self.root / "nodes" / node / name

    def env(self) -> dict[str, str]:
        """The environment that makes ssh the fake one."""
        return {"PATH": f"{self.root / 'bin'}:{os.environ['PATH']}", "KTEST_FAKE_NODES": str(self.root / "nodes")}

    def start(self, scenario: str, *flags: str) -> subprocess.Popen[str]:
        """Start `ktest run` for a test that is given as source."""
        path = self.root / "scenario.py"
        path.write_text(scenario, encoding="utf-8")
        args = [sys.executable, "-m", "ktest.engine", "run", str(path), "--site", str(self.root / "site.yaml")]
        return subprocess.Popen(
            [*args, *flags],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=dict(os.environ, **self.env()),
            stdin=subprocess.DEVNULL,
        )

    def finish(self, proc: subprocess.Popen[str]) -> Run:
        """Wait for a run that start() started."""
        output, _ = proc.communicate(timeout=120)
        return Run(proc.returncode, output, (self.root / "runs" / "latest").resolve())

    def run(self, scenario: str, *flags: str) -> Run:
        """Run `ktest run` for a test that is given as source."""
        return self.finish(self.start(scenario, *flags))
