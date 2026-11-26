"""The lab a trial runs in: settings from the site file's `vars.flannel`."""

from typing import Any

from ktest import Node, Test

DEFAULTS: dict[str, Any] = {
    "node": "beelink",
    "script_dir": "/work/private",  # private copies of the startup script (never in git): guard-vN
    "lab_dir": "/work",  # flannel-investigation/lab-data (lab copies of some experiment plays)
    "experiments": "/homelab/ansible-roles/experiments",
    "kubectl": "/tmp/k123-kubectl",  # the kubectl the localhost plays use (KUBECTL)
    "api_host": "10.1.1.28",  # the API server address Flannel and Multus use with api_endpoint_direct
    "refresh_credentials": "python3 /homelab/ansible-roles/operators/runner_credentials.py",
    "observe": True,  # ktest's node samplers across the reboot (adds data, not steps)
}

SUBNET_ENV = "/run/flannel/subnet.env"  # Flannel is ready once it wrote this


class Lab:
    """The lab node and the lab's paths, from the site file's `vars.flannel` (defaults above).
    `label` is the trial's lab label; side-log lines start with it, like the lab's did."""

    def __init__(self, t: Test, label: str = "") -> None:
        settings = t.settings("flannel", DEFAULTS)
        self.t = t
        self.label = label
        self.node: Node = t.nodes.pick(name=settings["node"], disruptable=True)
        self.script_dir: str = settings["script_dir"]
        self.lab_dir: str = settings["lab_dir"]
        self.experiments: str = settings["experiments"]
        self.kubectl: str = settings["kubectl"]
        self.refresh_credentials: str = settings["refresh_credentials"]
        self.api_host: str = settings["api_host"]
        self.observe: bool = settings["observe"]

    def note(self, log: str, line: str) -> None:
        """A line of one of the lab's side logs (kpdel.log, earlydel.log, ...), prefixed with the label like the lab's."""
        if self.label:
            self.t.note(log, f"{self.label} {line}")
        else:
            self.t.note(log, line)

    def flannel_ready(self) -> bool:
        """Flannel is up on the node: it wrote its subnet file."""
        return self.node.ok(f"test -s {SUBNET_ENV}")
