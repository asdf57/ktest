"""`ktest ls-inv`: each node, with each name that selects it. Read-only."""

import click

from ktest_api import Session
from ktest.cli import command


@command
def ls_inv(api: Session) -> None:
    """List the nodes. A node is selected by each of its names: the Kubernetes name, the name in the
    inventory, and the SSH address (for example `--set nodes=<any of them>`)."""
    rows = [("NAME", "INVENTORY", "ADDRESS", "CLUSTER", "GROUPS")]
    for n in api.nodes:
        rows.append((n.name, n.inventory_name, n.address, "yes" if n.in_cluster else "no", ",".join(n.groups)))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]) - 1)]
    for r in rows:
        click.echo("  ".join(f"{v:<{w}}" for v, w in zip(r, widths)) + "  " + r[-1])
