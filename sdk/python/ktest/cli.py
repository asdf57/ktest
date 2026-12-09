"""Write a ktest command. Put the file in the cmd/ directory of the checkout:

    # cmd/drain_and_reboot.py: `ktest drain-and-reboot NODE [--cold]`
    import click
    from ktest import KtestClient
    from ktest.cli import command

    @command
    @click.argument("node")
    @click.option("--cold", is_flag=True, help="A cold boot.")
    def drain_and_reboot(api: KtestClient, node: str, cold: bool) -> None:
        \"\"\"Drain the node, reboot it, and wait until it is Ready.\"\"\"

The function must have the name of the file. @command adds --site and --yes, opens a KtestClient
and gives it to the function as the first argument. When the function returns or fails, the
client closes and runs the undo entries.
"""

import functools
import os
import sys
from collections.abc import Callable
from typing import Any, NoReturn

import click

from .session import KtestClient

site_option = click.option("--site",
                           default=lambda: os.environ.get("KTEST_SITE") or "site.yaml",
                           show_default="$KTEST_SITE or ./site.yaml",
                           help="The site file.")
yes_option = click.option("--yes", is_flag=True, help="Do not ask before reboots.")


def fail(e: Exception) -> NoReturn:
    """Write `ktest: <error>` and exit with code 2."""
    sys.stdout.flush()
    click.echo(f"ktest: {e}", err=True)
    sys.exit(2)


def command(fn: Callable[..., None]) -> click.Command:
    """Make fn a ktest command. Put the click arguments and options of fn below @command."""

    @functools.wraps(fn)
    def run(site: str, yes: bool, **params: Any) -> None:
        try:
            with KtestClient(site=site, yes=yes) as api:
                fn(api, **params)
        except Exception as e:  # the same output as the built-in commands
            fail(e)

    return click.command()(site_option(yes_option(run)))
