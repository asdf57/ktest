"""The lab a trial runs in: settings from the site file's `vars.flannel`."""

from ktest import JSON, Node, Test

DEFAULTS: JSON = {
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
        self.node: Node = t.node(settings.str("node"))
        self.script_dir = settings.str("script_dir")
        self.lab_dir = settings.str("lab_dir")
        self.experiments = settings.str("experiments")
        self.kubectl = settings.str("kubectl")
        self.refresh_credentials = settings.str("refresh_credentials")
        self.api_host = settings.str("api_host")
        self.observe = settings.bool("observe")

    def note(self, log: str, line: str) -> None:
        """A line of one of the lab's side logs (kpdel.log, earlydel.log, ...), prefixed with the label like the lab's."""
        if self.label:
            self.t.note(log, f"{self.label} {line}")
        else:
            self.t.note(log, line)

    def flannel_ready(self) -> bool:
        """Flannel is up on the node: it wrote its subnet file."""
        return bool(self.node.file(SUBNET_ENV))
