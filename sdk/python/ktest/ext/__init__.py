"""Extensions: methods that a site or a family of tests adds to a Node.

An extension is a class that wraps one node. It gets the node in its constructor, and its methods
use the node's API (node.run, node.file, shell...):

    class Bmc(NodeExtension):
        def power(self) -> str:
            return shell(f"ipmitool -H {self.node.address}-bmc power status").stdout.strip()

    Bmc(node).power()

Thus an extension is typed like the rest of the API, and it needs no registration. One module in
ktest/ext/ for each extension; osb.py is an example.
"""

from .._api import Node


class NodeExtension:  # pylint: disable=too-few-public-methods
    """The base of a node extension: self.node is the node."""

    def __init__(self, node: Node) -> None:
        self.node = node


__all__ = ["NodeExtension"]
