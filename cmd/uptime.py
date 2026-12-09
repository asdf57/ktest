"""`ktest uptime [NODE...]`: the time since the last boot of each node. Read-only."""

import click

from ktest import KtestClient, Node, NodeGroup
from ktest.cli import command


@command
@click.argument("nodes", nargs=-1)
def uptime(api: KtestClient, nodes: tuple[str, ...]) -> None:
    """Show the time since the last boot of each node (default: all nodes)."""
    group = NodeGroup(api.node(n) for n in nodes) if nodes else NodeGroup(api.nodes)

    def read(node: Node) -> str:
        return node.run("uptime --pretty").stdout.strip()

    for node, text in zip(group, group.run(read)):  # all nodes at the same time
        click.echo(f"{node.name:<20} {text}")
