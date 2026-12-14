"""The ktest site file. ktest reads it and removes its own key: results. ktest_api parses the
other keys (the nodes, SSH, the kubeconfig, Ansible). This module
also writes the site file of `ktest init`."""

import json
import os
from dataclasses import dataclass, field
from typing import Any

import yaml
from ktest_api.engine.site import Site, SiteError, fill, inventory_nodes, parse, resolve_path

KEYS = ("results",)


class _Loader(yaml.SafeLoader):
    """The loader of safe_load, with two changes: a key that is given twice is an error, and timestamps stay strings."""


def _mapping(loader: _Loader, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
    loader.flatten_mapping(node)
    out: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in out:
            raise SiteError(f"line {key_node.start_mark.line + 1}: {key} is given twice")
        out[key] = loader.construct_object(value_node, deep=deep)
    return out


_Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)
_Loader.add_constructor("tag:yaml.org,2002:timestamp", lambda loader, node: loader.construct_scalar(node))


def read(path: str) -> dict[str, Any]:
    """The mapping in a YAML file. A key that is given twice is an error."""
    with open(path, encoding="utf-8") as f:
        data = yaml.load(f, Loader=_Loader)  # noqa: S506 - a SafeLoader subclass
    data = data if data is not None else {}
    if not isinstance(data, dict):
        raise SiteError("the file must be a mapping")
    return data


@dataclass
class Results:
    dir: str = ""


@dataclass
class Settings:
    results: Results = field(default_factory=Results)


def load(path: str) -> tuple[Site, Settings]:
    """Read a site file: the site for ktest_api, and the ktest keys with the defaults. Paths are
    relative to the site file.

    Raises SiteError if the file is not valid, or if it has no Ansible inventory (ansible.inventory)."""
    try:
        data = read(path)
        own = {k: data.pop(k) for k in KEYS if k in data}
        site = parse(data, path)
        s = fill(Settings, own, "")
    except (OSError, yaml.YAMLError, SiteError) as e:
        raise SiteError(f"{path}: {e}") from None
    if not site.ansible.inventory:
        raise SiteError(
            f"{path}: the site file has no Ansible inventory (ansible.inventory). The node groups and vars"
            " come from it. Write a site file with: ktest init --from-ansible-inventory <inventory> --force"
        )
    base = os.path.dirname(site.path)
    s.results.dir = resolve_path(base, s.results.dir or "runs")
    return site, s


@dataclass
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
    """The site file that `ktest init` writes."""
    nodes = inventory_nodes(opts.inventory, opts.group) if opts.inventory else []
    become = opts.become or "sudo"
    if become == "none":
        become = '""'
    out = [
        "# The ktest site file: how ktest connects to the nodes of this cluster. See DESIGN.md section 4.",
        f"kubeconfig: {opts.kubeconfig}",
        "",
        "ssh:",
    ]
    for key, value in (
        ("user", opts.user),
        ("identity", opts.identity),
        ("certificate", opts.certificate),
        ("proxy_jump", opts.proxy_jump),
    ):
        if value:
            out.append(f"  {key}: {value}")
    out += [
        f"  become: {become}",
        "  # strict_host_keys: true   # check the host keys against known_hosts (default: no check)",
        "",
        "# ktest gets the nodes from the kube API (the name and the addresses).",
        "# An entry below matches a node by its name or by one of its addresses.",
        "# ktest makes this match at each connection. The file does not store it.",
        "discover: true",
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
    if opts.project_dir or opts.inventory:
        out += ["", "ansible:"]
        if opts.project_dir:
            out.append(f"  project_dir: {opts.project_dir}")
        if opts.inventory:
            out.append(f"  inventory: {opts.inventory}")
    out += ["", "results:", "  dir: runs", ""]
    return "\n".join(out)
