"""Ansible plays as ktest callables, with their output streamed to the run log, and the
inventory's groups and vars (internal/backend/ansible in the Go engine)."""

import json
import os
import shutil
from collections.abc import Callable
from typing import Any

from ._go import Context, Struct, dumps, run_command
from .site import AnsibleCfg, SiteError, group_hosts


class AnsibleError(Exception):
    pass


class Runner:
    def __init__(self, cfg: AnsibleCfg, out: Callable[[str], None]) -> None:
        self.cfg = cfg
        self.out = out

    def available(self) -> None:
        """Raises unless ansible-playbook can be run."""
        if shutil.which(self.cfg.playbook) is None:
            how = "executable file not found in $PATH" if "/" not in self.cfg.playbook else "no such file or directory"
            raise AnsibleError(f'{self.cfg.playbook} not found: exec: "{self.cfg.playbook}": {how}')

    def resolve(self, play: str) -> str:
        """The play path: absolute, or relative to the project dir."""
        if os.path.isabs(play) or not self.cfg.project_dir:
            return play
        return os.path.join(self.cfg.project_dir, play)

    def play(self, ctx: Context, play: str, limit: str, vars_: dict[str, Any] | None, env: dict[str, str] | None) -> None:
        """One play limited to limit, extra vars as JSON; every output line goes to the run log."""
        args = [self.resolve(play)]
        if self.cfg.inventory:
            args += ["-i", self.cfg.inventory]
        if limit:
            args += ["-l", limit]
        if vars_:
            args += ["-e", dumps(vars_)]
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
            done = run_command(ctx, [self.cfg.playbook, *args], cwd=self.cfg.project_dir or None, env=environ, on_line=line, merge_stderr=True)
        except FileNotFoundError as e:
            raise AnsibleError(f"exec: {e}") from None
        if done.rc != 0:
            status = "signal: killed" if done.killed else f"exit status {done.rc}"
            raise AnsibleError(f"play {play} failed ({status}); last lines:\n" + "\n".join(tail))

    def inventory(self, ctx: Context) -> Struct:
        """The site's inventory: once as Ansible resolves it (merged hostvars), once with
        --export (each group's own vars)."""
        if not self.cfg.inventory:
            raise AnsibleError("the site file has no ansible.inventory; node groups and vars come from it")
        listing = self._inventory_json(ctx)
        export = self._inventory_json(ctx, "--export")
        return parse_inventory(listing, export)

    def _inventory_json(self, ctx: Context, *extra: str) -> bytes:
        binary = "ansible-inventory"
        if "/" in self.cfg.playbook:  # it sits next to ansible-playbook
            binary = os.path.join(os.path.dirname(self.cfg.playbook), binary)
        try:
            done = run_command(ctx, [binary, "-i", self.cfg.inventory, "--list", *extra], cwd=self.cfg.project_dir or None)
        except FileNotFoundError:
            raise AnsibleError(f'ansible-inventory: exec: "{binary}": executable file not found in $PATH') from None
        if done.rc != 0:
            raise AnsibleError("ansible-inventory: " + done.stderr.decode(errors="replace").strip())
        return done.stdout


def parse_inventory(listing: bytes, export: bytes) -> Struct:
    """`ansible-inventory --list` and `--list --export` combined:
    {"hosts": {host: {"groups", "hostvars"}}, "groups": {group: own vars}}."""
    try:
        groups: dict[str, Any] = json.loads(export)
    except ValueError as e:
        raise AnsibleError(f"ansible-inventory --export: {e}") from None
    try:
        merged: dict[str, Any] = json.loads(listing)
    except ValueError as e:
        raise AnsibleError(f"ansible-inventory --list: {e}") from None
    hostvars: dict[str, Any] = (merged.get("_meta") or {}).get("hostvars") or {}
    hosts: dict[str, Struct] = {}

    def host(name: str) -> Struct:
        h = hosts.get(name)
        if h is None:
            vars_ = hostvars.get(name)
            h = Struct(groups=[], hostvars=vars_ if vars_ is not None else {})
        return h

    for name in hostvars:
        hosts[name] = host(name)
    own: dict[str, Any] = {}
    for group, raw in groups.items():
        if group == "_meta":
            continue
        own[group] = (raw or {}).get("vars") or {}
        try:
            members = group_hosts(groups, group, set())
        except SiteError as e:
            raise AnsibleError(str(e)) from None
        for name in members:
            h = host(name)
            if group != "all" and group not in h["groups"]:
                h["groups"].append(group)
            hosts[name] = h
    for h in hosts.values():
        h["groups"].sort()
    return Struct(hosts=hosts, groups=own)
