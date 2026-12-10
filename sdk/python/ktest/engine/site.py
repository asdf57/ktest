"""The ktest site file. ktest reads it and removes its own keys: confirm_reboot, results and
health. ktest_api parses the other keys (the nodes, SSH, the kubeconfig, Ansible). This module
also writes the site file of `ktest init`."""

import json
import os
from dataclasses import dataclass, field

import yaml
from ktest_api.engine.site import Site, SiteError, fill, inventory_nodes, parse, read, resolve_path

KEYS = ("confirm_reboot", "results", "health")


@dataclass
class Results:
    dir: str = ""


@dataclass
class Settings:
    confirm_reboot: bool = True  # ask on the terminal before a reboot unless --yes
    results: Results = field(default_factory=Results)
    health: list[str] = field(default_factory=list)


def load(path: str) -> tuple[Site, Settings]:
    """Read a site file: the site for ktest_api, and the ktest keys with the defaults. Paths are
    relative to the site file."""
    try:
        data = read(path)
        own = {k: data.pop(k) for k in KEYS if k in data}
        site = parse(data, path)
        s = fill(Settings, own, "")
    except (OSError, yaml.YAMLError, SiteError) as e:
        raise SiteError(f"{path}: {e}") from None
    base = os.path.dirname(site.path)
    s.results.dir = resolve_path(base, s.results.dir or "runs")
    s.health = [resolve_path(base, h) for h in s.health]
    return site, s


class InitOptions:
    kubeconfig: str = ""
    user: str = ""
    identity: str = ""
    certificate: str = ""
    proxy_jump: str = ""
    become: str = ""
    inventory: str = ""
    group: str = ""
    project_dir: str = ""


def render(opts: InitOptions) -> str:
    """The site file `ktest init` writes."""
    nodes = inventory_nodes(opts.inventory, opts.group) if opts.inventory else []
    become = opts.become or "sudo"
    if become == "none":
        become = '""'
    out = [
        "# ktest site file: how to reach this cluster's nodes. See DESIGN.md section 4.",
        f"kubeconfig: {opts.kubeconfig}", "", "ssh:"
    ]
    for key, value in (("user", opts.user), ("identity", opts.identity), ("certificate", opts.certificate),
                       ("proxy_jump", opts.proxy_jump)):
        if value:
            out.append(f"  {key}: {value}")
    out += [
        f"  become: {become}",
        "  # strict_host_keys: true   # check the host keys against known_hosts (default: no check)", "",
        "# Nodes come from the kube API (name + InternalIP). Entries below override by name.", "discover: true"
    ]
    if nodes:
        out.append("nodes:")
        for n in nodes:
            out.append(f"  - name: {n.name}")
            if n.address:
                out.append(f"    address: {n.address}")
            if n.user:
                out.append(f"    user: {n.user}")
            if n.port:
                out.append(f"    port: {n.port}")
            if n.options:
                out.append("    options: " + json.dumps(n.options))
    else:
        out.append("nodes: []")
    out += ["", "confirm_reboot: true        # ask on the terminal before a reboot unless --yes"]
    if opts.project_dir or opts.inventory:
        out += ["", "ansible:"]
        if opts.project_dir:
            out.append(f"  project_dir: {opts.project_dir}")
        if opts.inventory:
            out.append(f"  inventory: {opts.inventory}")
    out += ["", "results:", "  dir: runs", ""]
    return "\n".join(out)
