"""The site file: what the nodes are, how to reach them over SSH, the kubeconfig,
and which backend provides each capability (internal/site in the Go engine)."""

import json
import os
import subprocess
from dataclasses import dataclass, field
from typing import Any

import yaml

from ._go import Struct, dumps, omit


class SiteError(Exception):
    pass


# --- strict YAML -> typed values, like sigs.k8s.io/yaml.UnmarshalStrict ----------------------

class _StrictLoader(yaml.SafeLoader):
    """YAML 1.1 like go-yaml v2; duplicate keys are an error; timestamps stay strings."""


def _construct_mapping(loader: _StrictLoader, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
    loader.flatten_mapping(node)
    out: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in out:
            raise SiteError(f'error converting YAML to JSON: yaml: unmarshal errors:\n  line {key_node.start_mark.line + 1}: key {json.dumps(str(key))} already set in map')
        out[key] = loader.construct_object(value_node, deep=deep)
    return out


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)
_StrictLoader.add_constructor("tag:yaml.org,2002:timestamp", lambda loader, node: loader.construct_scalar(node))


def yaml_to_json(text: str) -> Any:
    """YAML to the JSON value sigs.k8s.io/yaml would produce (map keys become strings)."""
    try:
        data = yaml.load(text, Loader=_StrictLoader)  # noqa: S506 - a SafeLoader subclass
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f"line {mark.line + 1}: " if mark is not None else ""
        raise SiteError(f"error converting YAML to JSON: yaml: {where}{getattr(e, 'problem', None) or e}") from None
    return _jsonify(data)


def _jsonify(v: Any) -> Any:
    if isinstance(v, dict):
        return {_key(k): _jsonify(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_jsonify(x) for x in v]
    return v


def _key(k: Any) -> str:
    if isinstance(k, bool):
        return "true" if k else "false"
    if k is None:
        return "null"
    if isinstance(k, float) and k.is_integer():
        return str(int(k))
    return str(k)


def _json_type(v: Any) -> str:
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    if isinstance(v, dict):
        return "object"
    return "null"


class _Field:
    def __init__(self, name: str, kind: Any) -> None:
        self.name = name
        self.kind = kind  # "str", "int", "bool", "any", ("list", kind), ("map", kind), a schema class, or a callable


def _decode(value: Any, kind: Any, struct: str, path: str) -> Any:
    def bad(gotype: str) -> SiteError:
        return SiteError(f"error unmarshaling JSON: while decoding JSON: json: cannot unmarshal {_json_type(value)} into Go struct field {struct}.{path} of type {gotype}")

    if value is None:
        return None
    if kind == "any":
        return value
    if kind == "str":
        if not isinstance(value, str):
            raise bad("string")
        return value
    if kind == "int":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise bad("int")
        if isinstance(value, float) and not value.is_integer():
            raise SiteError(f"error unmarshaling JSON: while decoding JSON: json: cannot unmarshal number {value} into Go struct field {struct}.{path} of type int")
        return int(value)
    if kind == "bool":
        if not isinstance(value, bool):
            raise bad("bool")
        return value
    if isinstance(kind, tuple) and kind[0] == "list":
        if not isinstance(value, list):
            raise bad("[]" + _gotype(kind[1]))
        return [_decode(x, kind[1], struct, path) for x in value]
    if isinstance(kind, tuple) and kind[0] == "map":
        if not isinstance(value, dict):
            raise bad("map[string]" + _gotype(kind[1]))
        return {k: _decode(x, kind[1], struct, path + "." + k) for k, x in value.items()}
    if isinstance(kind, type) and hasattr(kind, "FIELDS"):
        if not isinstance(value, dict):
            raise bad(str(getattr(kind, "GOTYPE")))
        return _decode_struct(value, kind, path)
    if callable(kind):
        return kind(value)
    raise AssertionError(kind)


def _gotype(kind: Any) -> str:
    if kind == "str":
        return "string"
    if kind == "any":
        return "interface {}"
    if isinstance(kind, str):
        return kind
    if isinstance(kind, type):
        return str(getattr(kind, "GOTYPE", kind.__name__))
    return "?"


def _decode_struct[T](value: dict[str, Any], cls: type[T], path: str) -> T:
    obj = cls()
    fields: dict[str, tuple[str, Any]] = getattr(cls, "FIELDS")
    for key, item in value.items():
        match = fields.get(key)
        attr = key
        if match is None:  # encoding/json matches field names case-insensitively
            for name, f in fields.items():
                if name.lower() == key.lower():
                    match, attr = f, name
                    break
        if match is None:
            raise SiteError(f'error unmarshaling JSON: while decoding JSON: json: unknown field "{key}"')
        sub = f"{path}.{attr}" if path else attr
        decoded = _decode(item, match[1], str(getattr(cls, "GOTYPE")), sub)
        if decoded is not None or match[1] in ("any",):
            setattr(obj, match[0], decoded)
    return obj


# --- the site file ------------------------------------------------------------------------

@dataclass
class SSH:
    GOTYPE = "SSH"
    FIELDS = {"user": ("user", "str"), "port": ("port", "int"), "identity": ("identity", "str"),
              "certificate": ("certificate", "str"), "proxy_jump": ("proxy_jump", "str"),
              "known_hosts": ("known_hosts", "str"), "strict_host_keys": ("strict_host_keys", "bool"),
              "become": ("become", "str"), "connect_timeout": ("connect_timeout", "int"),
              "options": ("options", ("list", "str"))}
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
    GOTYPE = "NodeSpec"
    FIELDS = {"name": ("name", "str"), "address": ("address", "str"), "user": ("user", "str"), "port": ("port", "int"),
              "options": ("options", ("list", "str"))}
    name: str = ""
    address: str = ""
    user: str = ""
    port: int = 0
    options: list[str] = field(default_factory=list)  # ssh -o options for this node only, after ssh.options


@dataclass
class Guards:
    GOTYPE = "Guards"
    FIELDS = {"max_disrupted": ("max_disrupted", "int"), "require_confirm": ("require_confirm", ("list", "str"))}
    max_disrupted: int = 0
    require_confirm: list[str] | None = None


@dataclass
class AnsibleCfg:
    GOTYPE = "Ansible"
    FIELDS = {"project_dir": ("project_dir", "str"), "inventory": ("inventory", "str"), "playbook": ("playbook", "str")}
    project_dir: str = ""
    inventory: str = ""
    playbook: str = ""


@dataclass
class Results:
    GOTYPE = "Results"
    FIELDS = {"dir": ("dir", "str")}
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

    def to_json(self) -> Any:
        if self.ansible is not None:
            return {"ansible": Struct(omit(play=self.ansible.play) | ({"vars": self.ansible.vars} if self.ansible.vars else {}))}
        if self.exec_command is not None:
            return {"exec": Struct(command=self.exec_command)}
        return self.name


def _backend(value: Any) -> BackendSpec:
    if isinstance(value, str):
        return BackendSpec(name=value)
    if not isinstance(value, dict):
        raise SiteError(f"backend must be a name or an object: json: cannot unmarshal {_json_type(value)} into Go value of type struct {{ Ansible *site.AnsiblePlay \"json:\\\"ansible\\\"\"; Exec *site.ExecCommand \"json:\\\"exec\\\"\" }}")
    ans, ex = value.get("ansible"), value.get("exec")
    if isinstance(ans, dict):
        vars_ = ans.get("vars")
        return BackendSpec(name="ansible", ansible=AnsiblePlay(play=str(ans.get("play") or ""), vars=vars_ if isinstance(vars_, dict) else None))
    if isinstance(ex, dict) and ex.get("command"):
        return BackendSpec(name="exec", exec_command=str(ex["command"]))
    raise SiteError("backend object needs one of: ansible, exec (with a command)")


@dataclass
class Site:
    GOTYPE = "Site"
    FIELDS = {"kubeconfig": ("kubeconfig", "str"), "ssh": ("ssh", SSH), "discover": ("discover", "bool"),
              "nodes": ("nodes", ("list", NodeSpec)), "guards": ("guards", Guards),
              "backends": ("backends", ("map", _backend)), "ansible": ("ansible", AnsibleCfg),
              "results": ("results", Results), "vars": ("vars", ("map", "any")),
              "health": ("health", ("list", "str")), "actions": ("actions", ("list", "str"))}
    kubeconfig: str = ""
    ssh: SSH = field(default_factory=SSH)
    discover: bool | None = None
    nodes: list[NodeSpec] = field(default_factory=list)
    guards: Guards = field(default_factory=Guards)
    backends: dict[str, BackendSpec] = field(default_factory=dict)
    ansible: AnsibleCfg = field(default_factory=AnsibleCfg)
    results: Results = field(default_factory=Results)
    vars: dict[str, Any] | None = None
    health: list[str] | None = None  # None (absent) and [] differ in run.info, as in Go
    actions: list[str] | None = None
    path: str = ""

    def spec(self, name: str) -> NodeSpec | None:
        for n in self.nodes:
            if n.name == name:
                return n
        return None


# Capabilities with a selectable backend and their defaults.
DEFAULT_BACKENDS = {"node.exec": "ssh", "node.reboot": "ssh"}


def known_backend_capabilities() -> list[str]:
    return sorted(DEFAULT_BACKENDS)


def load(path: str) -> Site:
    """Read and validate a site file and fill in defaults."""
    abs_path = os.path.abspath(path)
    try:
        with open(abs_path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        raise SiteError(f"open {abs_path}: no such file or directory") from None
    try:
        data = yaml_to_json(text)
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise SiteError(f"error unmarshaling JSON: while decoding JSON: json: cannot unmarshal {_json_type(data)} into Go value of type site.Site")
        s = _decode_struct(data, Site, "")
    except SiteError as e:
        raise SiteError(f"{path}: {e}") from None
    s.path = abs_path
    try:
        _normalize(s, os.path.dirname(abs_path))
    except SiteError as e:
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
    if s.backends["node.exec"].name != "ssh":
        raise SiteError("backends: node.exec supports only ssh")
    s.ansible.project_dir = resolve_path(base, s.ansible.project_dir)
    s.ansible.inventory = resolve_path(base, s.ansible.inventory)
    if s.ansible.playbook == "":
        s.ansible.playbook = "ansible-playbook"
    if s.results.dir == "":
        s.results.dir = "runs"
    s.results.dir = resolve_path(base, s.results.dir)
    if s.health is not None:
        s.health = [resolve_path(base, h) for h in s.health]
    if s.actions is not None:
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

    def to_json(self) -> Struct:
        out = Struct(name=self.name, address=self.address)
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
    # Go ranges over the map in random order; the first node without an address is the error.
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
        raise SiteError('ansible-inventory: exec: "ansible-inventory": executable file not found in $PATH') from None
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
                out.append("    options: " + dumps(n.options).replace('","', '", "'))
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
