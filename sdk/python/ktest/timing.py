"""Doing something at a point of a node's next boot, from the runner."""

import threading
from collections.abc import Callable

from ._api import Node, Test


def after_new_boot(t: Test, node: Node, old_boot_id: str, delay: float, action: Callable[[], None],
                   stopping: threading.Event, interval: float = 1) -> bool:
    """Wait until the API reports a boot other than old_boot_id for the node (polling every `interval` s),
    then `delay` s more, then run action(). Returns False when `stopping` was set first (action not run).
    Run it with t.background for actions during a reboot."""
    if not t.wait.new_boot(node, old_boot_id, interval=interval, stopping=stopping):
        return False
    if stopping.wait(delay):
        return False
    action()
    return True
