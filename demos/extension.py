"""Write a node extension: a class that adds methods to a node.

An extension is a subclass of NodeExtension. It gets the node in its constructor (self.node), and
its methods use the API of the node. ktest/ext/osb.py is a full example. Read-only.

    python3 demos/extension.py
"""

from lab import NODE, config

from ktest import KtestClient
from ktest.ext import NodeExtension


class Kubelet(NodeExtension):
    """Facts about the kubelet of a node."""

    def version(self) -> str:
        return self.node.run("kubelet --version").stdout.strip()

    def config_file(self) -> str:
        """The path of the kubelet config file, from the command line of the kubelet process."""
        cmdline = self.node.run("tr '\\0' ' ' < /proc/$(pgrep -xo kubelet)/cmdline").stdout
        for word in cmdline.split():
            if word.startswith("--config="):
                return word.removeprefix("--config=")
        return ""


with KtestClient(config()) as api:
    kubelet = Kubelet(api.node(NODE))
    print(f"{NODE}: {kubelet.version()}, config {kubelet.config_file() or 'not set'}")
