"""The site file: what the nodes are, how to reach them over SSH, the kubeconfig,
and which backend provides each capability."""

import dataclasses
import json
import os
import subprocess
import types
import typing
from dataclasses import dataclass, field
from typing import Any

import yaml


class SiteError(Exception):
    pass


class _Loader(yaml.SafeLoader):
    """safe_load, but a key given twice is an error and timestamps stay strings."""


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


# --- the site file ------------------------------------------------------------------------

@dataclass
class SSH:
    user: str = ""
    port: int = 0
    identity: str = ""
    certificate: str = ""
    proxy_jump: str = ""
    known_hosts: str = ""
    strict_host_keys: bool | None = None
    become: str = ""
    connect_timeout: int = 0
    options: list[str] = field(default_factory=list)


@dataclass
class NodeSpec:
    name: str = ""
    address: str = ""
    user: str = ""
    port: int = 0
    options: list[str] = field(default_factory=list)  # ssh -o options for this node only, after ssh.options


@dataclass
class Guards:
    max_disrupted: int = 0
    require_confirm: list[str] | None = None  # None: the default; [] asks for nothing


@dataclass
class AnsibleCfg:
    project_dir: str = ""
    inventory: str = ""
    playbook: str = ""


@dataclass
class Results:
    dir: str = ""


@dataclass
class AnsiblePlay:
    play: str = ""
    vars: dict[str, Any] | None = None


@dataclass
class BackendSpec:
    """A bare name ("ssh") or an object naming the backend with its settings."""
    name: str = ""
    ansible: AnsiblePlay | None = None
    exec_command: str | None = None


def _backend(value: Any, where: str) -> BackendSpec:
    if isinstance(value, str):
        return BackendSpec(name=value)
    if not isinstance(value, dict):
        raise SiteError(f"{where}: want a backend name or an object, got {value!r}")
    ans, ex = value.get("ansible"), value.get("exec")
    if isinstance(ans, dict):
        vars_ = ans.get("vars")
        return BackendSpec(name="ansible", ansible=AnsiblePlay(play=str(ans.get("play") or ""), vars=vars_ if isinstance(vars_, dict) else None))
    if isinstance(ex, dict) and ex.get("command"):
        return BackendSpec(name="exec", exec_command=str(ex["command"]))
    raise SiteError(f"{where}: a backend object needs one of: ansible, exec (with a command)")


@dataclass
class Site:
    kubeconfig: str = ""
    ssh: SSH = field(default_factory=SSH)
    discover: bool | None = None
    nodes: list[NodeSpec] = field(default_factory=list)
    guards: Guards = field(default_factory=Guards)
    backends: dict[str, BackendSpec] = field(default_factory=dict)
    ansible: AnsibleCfg = field(default_factory=AnsibleCfg)
    results: Results = field(default_factory=Results)
    vars: dict[str, Any] = field(default_factory=dict)
    health: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    path: str = field(default="", init=False)  # the file itself, not a key in it

    def spec(self, name: str) -> NodeSpec | None:
        for n in self.nodes:
            if n.name == name:
                return n
        return None


_SCALARS: dict[Any, str] = {str: "a string", int: "an integer", bool: "true or false"}


def _value(value: Any, hint: Any, where: str) -> Any:
    """value checked against a field's type hint; dataclasses are filled from mappings."""
    origin, args = typing.get_origin(hint), typing.get_args(hint)
    if hint is Any:
        return value
    if origin is types.UnionType:  # X | None; a null was already left out
        return _value(value, args[0], where)
    if origin is list:
        if not isinstance(value, list):
            raise SiteError(f"{where}: want a list, got {value!r}")
        return [_value(v, args[0], f"{where}[{i}]") for i, v in enumerate(value)]
    if origin is dict:
        if not isinstance(value, dict):
            raise SiteError(f"{where}: want a mapping, got {value!r}")
        return {str(k): _value(v, args[1], f"{where}.{k}") for k, v in value.items()}
    if hint is BackendSpec:
        return _backend(value, where)
    if dataclasses.is_dataclass(hint):
        return _fill(typing.cast("type", hint), value, where)
    if isinstance(value, hint) and (hint is bool or not isinstance(value, bool)):
        return value
    raise SiteError(f"{where}: want {_SCALARS[hint]}, got {value!r}")


def _fill[T](cls: type[T], data: Any, where: str) -> T:
    """A dataclass from a mapping: unknown keys and values of the wrong type are errors."""
    if not isinstance(data, dict):
        raise SiteError(f"{where or 'the top level'}: want a mapping, got {data!r}")
    hints = typing.get_type_hints(cls)
    keys = {f.name for f in dataclasses.fields(typing.cast("Any", cls)) if f.init}
    obj = cls()
    for key, value in data.items():
        name = f"{where}.{key}" if where else str(key)
        if key not in keys:
            raise SiteError(f"{name}: unknown key")
        if value is not None:
            setattr(obj, key, _value(value, hints[key], name))
    return obj


# What a site can choose a backend for, and the default. (Commands always go over SSH.)
DEFAULT_BACKENDS = {"node.reboot": "ssh"}


def known_backend_capabilities() -> list[str]:
    return sorted(DEFAULT_BACKENDS)


def load(path: str) -> Site:
    """Read and validate a site file and fill in defaults."""
    abs_path = os.path.abspath(path)
    try:
        with open(abs_path, encoding="utf-8") as f:
            data = yaml.load(f, Loader=_Loader)  # noqa: S506 - a SafeLoader subclass
        s = _fill(Site, data if data is not None else {}, "")
        s.path = abs_path
        _normalize(s, os.path.dirname(abs_path))
    except (OSError, yaml.YAMLError, SiteError) as e:
        raise SiteError(f"{path}: {e}") from None
    return s

def _normalize(s: Site, base: str) -> None:
    if s.kubeconfig == "":
        s.kubeconfig = os.environ.get("KUBECONFIG", "")
    if s.kubeconfig == "":
        raise SiteError("kubeconfig is required")
    s.kubeconfig = resolve_path(base, s.kubeconfig)
    s.ssh.identity = resolve_path(base, s.ssh.identity)
    s.ssh.certificate = resolve_path(base, s.ssh.certificate)
    s.ssh.known_hosts = resolve_path(base, s.ssh.known_hosts)
    if s.ssh.connect_timeout == 0:
        s.ssh.connect_timeout = 10
    if s.ssh.become not in ("", "sudo"):
        raise SiteError('ssh.become: only "sudo" or empty is supported')
    if s.discover is None:
        s.discover = True
    seen: set[str] = set()
    for n in s.nodes:
        if n.name == "":
            raise SiteError("nodes: every entry needs a name")
        if n.name in seen:
            raise SiteError(f"nodes: {n.name} is listed twice")
        seen.add(n.name)
    if s.guards.max_disrupted == 0:
        s.guards.max_disrupted = 1
    if s.guards.require_confirm is None:
        s.guards.require_confirm = ["node.reboot"]
    for capability in s.backends:
        if capability not in DEFAULT_BACKENDS:
            raise SiteError(f'backends: unknown capability "{capability}" (known: {", ".join(known_backend_capabilities())})')
    for capability, name in DEFAULT_BACKENDS.items():
        if capability not in s.backends:
            s.backends[capability] = BackendSpec(name=name)
    s.ansible.project_dir = resolve_path(base, s.ansible.project_dir)
    s.ansible.inventory = resolve_path(base, s.ansible.inventory)
    if s.ansible.playbook == "":
        s.ansible.playbook = "ansible-playbook"
    if s.results.dir == "":
        s.results.dir = "runs"
    s.results.dir = resolve_path(base, s.results.dir)
    s.health = [resolve_path(base, h) for h in s.health]
    s.actions = [resolve_path(base, a) for a in s.actions]


def resolve_path(base: str, p: str) -> str:
    """Expand ~ and make relative paths relative to the site file."""
    if p == "":
        return ""
    if p == "~" or p.startswith("~/"):
        home = os.path.expanduser("~")
        if home != "~":
            p = os.path.join(home, p[1:].lstrip("/")) if p != "~" else home
    if not os.path.isabs(p):
        p = os.path.join(base, p)
    return os.path.normpath(p)


# --- resolved nodes ---------------------------------------------------------------------------

@dataclass
class Node:
    """A resolved node: discovered from the kube API and/or listed in the site."""
    name: str
    address: str = ""
    user: str = ""
    port: int = 0
    options: list[str] = field(default_factory=list)
    in_cluster: bool = False

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "address": self.address}
        if self.user:
            out["user"] = self.user
        if self.port:
            out["port"] = self.port
        if self.options:
            out["options"] = self.options
        out["in_cluster"] = self.in_cluster
        return out


@dataclass
class Discovered:
    name: str
    internal_ip: str = ""


def resolve(s: Site, discovered: list[Discovered]) -> tuple[list[Node], list[str]]:
    """Merge discovered nodes with the site's entries (site wins field by field)."""
    warnings: list[str] = []
    by_name: dict[str, Node] = {}
    if s.discover:
        for d in discovered:
            by_name[d.name] = Node(name=d.name, address=d.internal_ip, in_cluster=True)
    else:
        known = {d.name for d in discovered}
        for spec in s.nodes:
            by_name[spec.name] = Node(name=spec.name, in_cluster=spec.name in known)
    for spec in s.nodes:
        n = by_name.get(spec.name)
        if n is None:
            n = Node(name=spec.name)
            warnings.append(f"node {spec.name} is in the site file but not in the cluster")
        if spec.address:
            n.address = spec.address
        n.user = spec.user
        n.port = spec.port
        n.options = spec.options
        by_name[spec.name] = n
    nodes: list[Node] = []
    for n in sorted(by_name.values(), key=lambda n: n.name):
        if n.address == "":
            raise SiteError(f"node {n.name} has no address: set nodes[].address in the site file")
        if n.user == "":
            n.user = s.ssh.user
        if n.port == 0:
            n.port = s.ssh.port
        nodes.append(n)
    return nodes, warnings


# --- Ansible inventory groups ------------------------------------------------------------------

def group_hosts(inv: dict[str, Any], group: str, seen: set[str]) -> list[str]:
    """The hosts of a group and its children, from `ansible-inventory --list` output."""
    if group in seen:
        return []
    seen.add(group)
    if group not in inv:
        raise SiteError(f'inventory has no group "{group}"')
    g: dict[str, Any] = inv[group] or {}
    hosts: list[str] = [str(h) for h in g.get("hosts") or []]
    for child in g.get("children") or []:
        if child not in inv:
            continue  # listed but empty: ansible-inventory leaves e.g. "ungrouped" out
        hosts.extend(group_hosts(inv, child, seen))
    return hosts


def inventory_nodes(inventory: str, group: str) -> list[NodeSpec]:
    """Hosts from an Ansible inventory, with `ansible-inventory --list`."""
    try:
        proc = subprocess.run(["ansible-inventory", "-i", inventory, "--list"], capture_output=True, check=False)
    except FileNotFoundError:
        raise SiteError("ansible-inventory not found") from None
    if proc.returncode != 0:
        raise SiteError("ansible-inventory: " + proc.stderr.decode(errors="replace").strip())
    inv = json.loads(proc.stdout)
    hostvars = (inv.get("_meta") or {}).get("hostvars") or {}
    hosts = sorted(set(group_hosts(inv, group or "all", set())))
    nodes = []
    for h in hosts:
        v = hostvars.get(h) or {}
        n = NodeSpec(name=h)
        if isinstance(v.get("ansible_host"), str):
            n.address = v["ansible_host"]
        if isinstance(v.get("ansible_user"), str):
            n.user = v["ansible_user"]
        if isinstance(v.get("ansible_port"), (int, float)) and not isinstance(v.get("ansible_port"), bool):
            n.port = int(v["ansible_port"])
        if isinstance(v.get("ansible_ssh_common_args"), str):
            n.options = ssh_options(v["ansible_ssh_common_args"])
        key = v.get("ansible_ssh_private_key_file")
        if isinstance(key, str) and key:
            n.options.append("IdentityFile=" + _expand_home(key))
        nodes.append(n)
    return nodes


def ssh_options(args: str) -> list[str]:
    """The -o options of an ssh argument string (ansible_ssh_common_args), e.g. "-o HostKeyAlias=x
    -oUser=y" -> [HostKeyAlias=x, User=y]."""
    out: list[str] = []
    fields = args.split()
    i = 0
    while i < len(fields):
        f = fields[i]
        if f == "-o" and i + 1 < len(fields):
            i += 1
            out.append(fields[i].strip("\"'"))
        elif f.startswith("-o") and len(f) > 2:
            out.append(f[2:].strip("\"'"))
        i += 1
    return out


def _expand_home(p: str) -> str:
    """A leading ~/ as the home directory."""
    home = os.path.expanduser("~")
    return os.path.join(home, p[2:]) if p.startswith("~/") and home != "~" else p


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
    """The site file `ktest init` writes."""
    nodes = inventory_nodes(opts.inventory, opts.group) if opts.inventory else []
    become = opts.become or "sudo"
    if become == "none":
        become = '""'
    out = ["# ktest site file: how to reach this cluster's nodes. See DESIGN.md section 4.",
           f"kubeconfig: {opts.kubeconfig}", "", "ssh:"]
    for key, value in (("user", opts.user), ("identity", opts.identity), ("certificate", opts.certificate), ("proxy_jump", opts.proxy_jump)):
        if value:
            out.append(f"  {key}: {value}")
    out += [f"  become: {become}", "  # known_hosts: ~/.ssh/known_hosts   # host keys are checked strictly", "",
            "# Nodes come from the kube API (name + InternalIP). Entries below override by name.", "discover: true"]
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
    out += ["", "guards:", "  max_disrupted: 1                 # nodes disrupted at the same time",
            "  require_confirm: [node.reboot]   # asked on the terminal unless --yes", "", "backends:",
            "  node.reboot: ssh                 # or: { ansible: { play: plays/reboot.yml, vars: {} } }"]
    if opts.project_dir or opts.inventory:
        out += ["", "ansible:"]
        if opts.project_dir:
            out.append(f"  project_dir: {opts.project_dir}")
        if opts.inventory:
            out.append(f"  inventory: {opts.inventory}")
    out += ["", "results:", "  dir: runs", ""]
    return "\n".join(out)
