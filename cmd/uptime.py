"""`ktest uptime [NODE...]`: the time since the last boot of each node. Read-only."""

import click

from ktest_api import NodeGroup, Platform
from ktest.cli import command


@command
@click.argument("nodes", nargs=-1)
def uptime(api: Platform, nodes: tuple[str, ...]) -> None:
    """Show the time since the last boot of each node (default: all nodes)."""
    group = NodeGroup(api.node(n) for n in nodes) if nodes else NodeGroup(api.nodes)
    texts = group.run(lambda node: node.run("uptime --pretty").stdout.strip())  # all nodes at the same time
    for node, text in zip(group, texts):
        click.echo(f"{node.name:<20} {text}")
