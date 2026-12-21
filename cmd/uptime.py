"""`ktest uptime [NODE...]`: the time since the last boot of each node. Read-only."""

import click
from ktest_api import NodeGroup, NotFound, Platform

from ktest.cli import command


@command
@click.argument("nodes", nargs=-1)
def uptime(api: Platform, nodes: tuple[str, ...]) -> None:
    """Show the time since the last boot of each node (default: all nodes)."""
    found = [api.node(n) for n in nodes]
    unknown = [n for n, node in zip(nodes, found) if node is None]
    if unknown:
        raise NotFound(f"no node {', '.join(unknown)} in the inventory")
    group = NodeGroup(node for node in found if node is not None) if nodes else NodeGroup(api.nodes)
    texts = group.run(lambda node: node.run("uptime --pretty").stdout.strip())  # all nodes at the same time
    for node, text in zip(group, texts):
        click.echo(f"{node.name:<20} {text}")
