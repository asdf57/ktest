"""Experiments that are switched on or off by one Ansible play with a mode
variable (the pattern of `play X -e mode=install` / `-e mode=uninstall`).

    BOOT_DELAY = PlayToggle("experiments/boot_delay/play.yml")
    BOOT_DELAY.set(t, node, on=delay > 0, vars={"boot_delay_seconds": delay})

set() runs the play every time, on or off, so the node ends up in a known
state whatever ran before. It journals no undo: the next run sets it again.
Pass undo=True to switch it back off at cleanup instead.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from ._api import Node, Test
from ._json import JSONInput


@dataclass(frozen=True)
class PlayToggle:
    play: str
    localhost: bool = False  # the play runs against localhost (e.g. it changes cluster objects with kubectl)
    on_mode: str = "install"
    off_mode: str = "uninstall"

    def set(self, t: Test, node: Node | str | None, on: bool, vars: Mapping[str, JSONInput] | None = None,
            env: dict[str, str] | None = None, undo: bool = False) -> None:
        if not on:
            # Switching off runs the off mode without the on-mode variables, and needs no undo.
            t.ansible.play(self.play, limit=self._limit(node), vars={"mode": self.off_mode}, env=env)
            return
        undo_vars = None
        if undo:
            undo_vars = {"mode": self.off_mode}
        t.ansible.play(self.play, limit=self._limit(node), vars={"mode": self.on_mode, **(vars or {})},
                       undo_vars=undo_vars, env=env)

    def run(self, t: Test, node: Node | str | None, mode: str, vars: Mapping[str, JSONInput] | None = None, env: dict[str, str] | None = None) -> None:
        """Run the play with any other mode (e.g. "run")."""
        t.ansible.play(self.play, limit=self._limit(node), vars={"mode": mode, **(vars or {})}, env=env)

    def _limit(self, node: Node | str | None) -> Node | str | None:
        """Plays that run against localhost get no host limit."""
        if self.localhost:
            return None
        return node
