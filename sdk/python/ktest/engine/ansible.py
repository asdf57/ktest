"""Ansible plays, with their output in the run log, and the groups and vars of the inventory."""

import json
import os
import shutil
from collections.abc import Callable
from typing import Any

from .proc import Context, run_command
from .site import AnsibleCfg, SiteError, group_hosts, list_inventory


class AnsibleError(Exception):
    pass


class Runner:

    def __init__(self, cfg: AnsibleCfg, out: Callable[[str], None]) -> None:
        self.cfg = cfg
        self.out = out

    def available(self) -> None:
        """Raises unless ansible-playbook can be run."""
        if shutil.which(self.cfg.playbook) is None:
            raise AnsibleError(f"{self.cfg.playbook} not found")

    def resolve(self, play: str) -> str:
        """The play path: absolute, or relative to the project dir."""
        if os.path.isabs(play) or not self.cfg.project_dir:
            return play
        return os.path.join(self.cfg.project_dir, play)

    def play(self, ctx: Context, play: str, limit: str, vars_: dict[str, Any] | None,
             env: dict[str, str] | None) -> None:
        """One play limited to limit, extra vars as JSON; every output line goes to the run log."""
        args = [self.resolve(play)]
        if self.cfg.inventory:
            args += ["-i", self.cfg.inventory]
        if limit:
            args += ["-l", limit]
        if vars_:
            args += ["-e", json.dumps(vars_)]
        environ = dict(os.environ)
        environ.update({"ANSIBLE_FORCE_COLOR": "0", "PYTHONUNBUFFERED": "1"})
        environ.update(env or {})
        self.out(f"ansible| {self.cfg.playbook} {' '.join(args)}")
        tail: list[str] = []

        def line(text: str) -> None:
            if not text.strip():
                return
            self.out(f"ansible| {text}")
            tail.append(text)
            del tail[:-20]

        try:
            done = run_command(ctx, [self.cfg.playbook, *args],
                               cwd=self.cfg.project_dir or None,
                               env=environ,
                               on_line=line,
                               merge_stderr=True)
        except FileNotFoundError as e:
            raise AnsibleError(f"running {self.cfg.playbook}: {e}") from None
        if done.rc != 0:
            status = "killed" if done.killed else f"exit status {done.rc}"
            raise AnsibleError(f"play {play} failed ({status}); last lines:\n" + "\n".join(tail))

    def inventory(self) -> dict[str, Any]:
        """The hosts of the site inventory, with their groups and hostvars."""
        if not self.cfg.inventory:
            raise AnsibleError("the site file has no ansible.inventory; node groups and vars come from it")
        binary = "ansible-inventory"
        if "/" in self.cfg.playbook:  # it is next to ansible-playbook
            binary = os.path.join(os.path.dirname(self.cfg.playbook), binary)
        try:
            return parse_inventory(list_inventory(self.cfg.inventory, binary, self.cfg.project_dir or None))
        except SiteError as e:
            raise AnsibleError(str(e)) from None


def parse_inventory(listing: dict[str, Any]) -> dict[str, Any]:
    """`ansible-inventory --list` as {"hosts": {host: {"groups", "hostvars"}}}."""
    hostvars: dict[str, Any] = (listing.get("_meta") or {}).get("hostvars") or {}
    hosts: dict[str, dict[str, Any]] = {name: {"groups": [], "hostvars": v or {}} for name, v in hostvars.items()}
    for group in listing:
        if group == "_meta":
            continue
        for name in group_hosts(listing, group, set()):
            h = hosts.setdefault(name, {"groups": [], "hostvars": {}})
            if group != "all" and group not in h["groups"]:
                h["groups"].append(group)
    for h in hosts.values():
        h["groups"].sort()
    return {"hosts": hosts}
