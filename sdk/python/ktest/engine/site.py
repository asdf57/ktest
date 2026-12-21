"""The ktest site file: the cluster, SSH, the Ansible inventory and the results directory. ktest reads
it, and opens a ktest_api.Platform with its values (platform_keywords). This module also writes the
site file of `ktest init`."""

import dataclasses
import os
import types
import typing
from dataclasses import dataclass, field
from typing import Any, TypeVar

import ktest_api
import yaml

T = TypeVar("T")


class SiteError(ktest_api.Error):
    """The site file is not valid."""


@dataclass
class SSH:
    user: str = ""  # replaces ansible_user
    identity: str = ""
    certificate: str = ""
    proxy_jump: str = ""
    known_hosts: str = ""
    strict_host_keys: bool = False  # True: check the SSH host keys against known_hosts
    connect_timeout: int = 0
    options: list[str] = field(default_factory=list)  # more ssh -o options


@dataclass
class Ansible:
    inventory: str = ""
    project_dir: str = ""


@dataclass
class Results:
    dir: str = ""


@dataclass
class Site:
    kubeconfig: str = ""
    kube_context: str = ""  # a context of the kubeconfig; default: its current-context
    ssh: SSH = field(default_factory=SSH)
    ansible: Ansible = field(default_factory=Ansible)
    results: Results = field(default_factory=Results)
    path: str = field(default="", init=False)  # the path of the file, not a key in the file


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


_SCALARS: dict[Any, str] = {str: "a string", int: "an integer", bool: "true or false"}


def _value(value: Any, hint: Any, where: str) -> Any:
    """Returns the value, checked against the type hint of a field. A dataclass gets its values from a mapping.

    Raises SiteError if the value has the wrong type."""
    origin, args = typing.get_origin(hint), typing.get_args(hint)
    if origin is types.UnionType:  # X | None. The caller already left out a null.
        return _value(value, args[0], where)
    if origin is list:
        if not isinstance(value, list):
            raise SiteError(f"{where}: want a list, got {value!r}")
        return [_value(v, args[0], f"{where}[{i}]") for i, v in enumerate(value)]
    if dataclasses.is_dataclass(hint):
        return fill(typing.cast("type", hint), value, where)
    if isinstance(value, hint) and (hint is bool or not isinstance(value, bool)):
        return value
    raise SiteError(f"{where}: want {_SCALARS[hint]}, got {value!r}")


def fill(cls: type[T], data: Any, where: str) -> T:
    """Returns a dataclass from a mapping.

    Raises SiteError for an unknown key or a value of the wrong type."""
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


def resolve_path(base: str, p: str) -> str:
    """Expand ~ and make a relative path relative to the base directory. An empty path stays empty."""
    if p == "":
        return ""
    p = os.path.expanduser(p)
    return os.path.normpath(p if os.path.isabs(p) else os.path.join(base, p))


def parse(data: dict[str, Any], path: str = "") -> Site:
    """Returns the site in a mapping, with the defaults. path is the file that the mapping comes from.
    Relative paths are relative to its directory, or to the current directory when path is empty.

    Raises SiteError for an unknown key, a value of the wrong type, a missing kubeconfig or a missing
    inventory."""
    s = fill(Site, data, "")
    s.path = os.path.abspath(path) if path else ""
    base = os.path.dirname(s.path) if path else os.getcwd()
    s.kubeconfig = s.kubeconfig or os.environ.get("KUBECONFIG", "")
    if not s.kubeconfig:
        raise SiteError("kubeconfig is required")
    if not s.ansible.inventory:
        raise SiteError(
            "the site file has no Ansible inventory (ansible.inventory). The nodes, groups and vars come"
            " from it. Write a site file with: ktest init --from-ansible-inventory <inventory> --force"
        )
    for obj, name in (
        (s, "kubeconfig"),
        (s.ssh, "identity"),
        (s.ssh, "certificate"),
        (s.ssh, "known_hosts"),
        (s.ansible, "inventory"),
        (s.ansible, "project_dir"),
    ):
        setattr(obj, name, resolve_path(base, getattr(obj, name)))
    s.results.dir = resolve_path(base, s.results.dir or "runs")
    return s


def load(path: str) -> Site:
    """Read a site file, with the defaults. Paths are relative to the site file.

    Raises SiteError if the file is not valid."""
    try:
        return parse(read(path), path)
    except (OSError, yaml.YAMLError, SiteError) as e:
        raise SiteError(f"{path}: {e}") from None


def platform_keywords(s: Site) -> dict[str, Any]:
    """The keywords of ktest_api.Platform for the site.

    Without strict_host_keys, ssh does not check the host keys. It records them in known_hosts if it
    is given. Without ssh.identity, ktest-api uses $KTEST_SSH_KEY if it is set, else the SSH config."""
    options = list(s.ssh.options)
    if s.ssh.certificate:
        options.append("CertificateFile=" + s.ssh.certificate)
    if s.ssh.proxy_jump:
        options.append("ProxyJump=" + s.ssh.proxy_jump)
    if s.ssh.connect_timeout:
        options.append(f"ConnectTimeout={s.ssh.connect_timeout}")
    options.append("StrictHostKeyChecking=" + ("yes" if s.ssh.strict_host_keys else "no"))
    if s.ssh.known_hosts or not s.ssh.strict_host_keys:
        options.append("UserKnownHostsFile=" + (s.ssh.known_hosts or "/dev/null"))
    return {
        "inventory": s.ansible.inventory,
        "ssh_key": s.ssh.identity or None,
        "user": s.ssh.user or None,
        "ssh_options": options,
        "kubeconfig": s.kubeconfig,
        "context": s.kube_context or None,
        "project_dir": s.ansible.project_dir or None,
        # A test runs many commands: one SSH login for each node.
        "share_connections": ktest_api.SharedConnectionConfig(),
    }


@dataclass
class InitOptions:
    kubeconfig: str = ""
    user: str = ""
    identity: str = ""
    certificate: str = ""
    proxy_jump: str = ""
    inventory: str = ""
    project_dir: str = ""


def render(opts: InitOptions) -> str:
    """The site file that `ktest init` writes."""
    out = [
        '# The ktest site file: how ktest connects to the nodes of this cluster. See README.md, "The site file".',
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
        "  # strict_host_keys: true   # check the host keys against known_hosts (default: no check)",
        "",
        "# The nodes are the hosts of the inventory. A host that is a Kubernetes node (by name or address)",
        "# gets its Kubernetes name.",
        "ansible:",
        f"  inventory: {opts.inventory}",
    ]
    if opts.project_dir:
        out.append(f"  project_dir: {opts.project_dir}")
    out += ["", "results:", "  dir: runs", ""]
    return "\n".join(out)
