"""ktest from your own Python program or a prompt: the engine runs in this process (no `ktest run`,
no background process).

    from ktest import KtestClient

    api = KtestClient({
        "inventory": "hosts.yaml",          # the nodes, their groups and vars
        "ssh_key": "~/.ssh/id_ed25519",
        # "kubeconfig": "...",              # default: $KUBECONFIG, then ~/.kube/config
    })
    api.node("worker-1").read("uname -r").stdout
    api.k8s.apply({...})                    # journalled, like in a scenario
    api.close()                             # undo what was changed, write the verdicts

`with KtestClient({...}) as api:` closes at the end of the block; otherwise it closes when Python
exits. Everything a scenario's `t` has works the same, and the session is a run dir like any other
(`ktest recover <dir>` if the process dies before closing)."""

import atexit
import json
import os
import shutil
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping
from types import TracebackType
from typing import TextIO, TypedDict, Unpack, cast

from . import _rpc
from ._api import Test
from ._json import JSON, Json, JSONInput, JSONValue, get_list, get_str, plain


class KtestConfig(TypedDict, total=False):
    """What KtestClient takes (every key optional). Either `site` (a site file), or the pieces of one:

    inventory: an Ansible inventory; its hosts (or those of `group`) are the nodes, with their
        ansible_host/ansible_user/ansible_port (without ansible_host, the name is the address, as
        Ansible does), ansible_ssh_common_args (-o options such as HostKeyAlias) and
        ansible_ssh_private_key_file, groups and vars (node.groups, node.hostvars); also the
        inventory for api.ansible.play. Without it the nodes come from the cluster.
    ansible_dir: the Ansible project dir: api.ansible.play("plays/x.yml") paths are relative to it and
        ansible-playbook runs there (default: the inventory's directory).
    kubeconfig: default $KUBECONFIG, then ~/.kube/config.
    ssh_key: the private key for every node, or {node name: key} for a key per node.
    ssh_user: the SSH user (default: the inventory's, then ssh's own config).
    known_hosts, strict_host_keys: host key checking (default strict); False accepts new keys.
    sudo: node commands under sudo (default: unless ssh_user is root).
    reboot: a command that reboots a node, for node.reboot() (with KTEST_NODE, KTEST_NODE_ADDRESS
        and KTEST_BOOT_ID set); default `systemctl reboot` over SSH.
    actions: site action files (node.<action>() calls).
    vars: free-form settings (api.vars, api.settings()).
    results: where the session's run dir goes (default ./ktest-runs).
    dry_run: log changes instead of making them.
    yes: do not ask on the terminal before reboots.
    out: where the log goes (default stdout).
    """

    inventory: str
    group: str
    ansible_dir: str
    kubeconfig: str
    ssh_key: str | dict[str, str]
    ssh_user: str
    known_hosts: str
    strict_host_keys: bool
    sudo: bool
    site: str
    reboot: str
    actions: list[str]
    vars: dict[str, JSONValue]
    results: str
    dry_run: bool
    yes: bool
    out: TextIO


_open: "KtestClient | None" = None
_lock = threading.Lock()


class KtestClient(Test):
    """A connection to a cluster and its nodes, with the engine in this process. Takes a config dict
    (see KtestConfig) and/or keyword arguments. close() undoes the changes and writes the verdicts."""

    def __init__(self, config: KtestConfig | None = None, /, **options: Unpack[KtestConfig]) -> None:
        global _open
        cfg: KtestConfig = {**(config or {}), **options}
        unknown = sorted(set(cfg) - set(KtestConfig.__annotations__))
        if unknown:
            raise TypeError(f"KtestClient: unknown config keys {unknown} (known: {sorted(KtestConfig.__annotations__)})")
        with _lock:
            if _open is not None and not _open.status:
                raise RuntimeError("a KtestClient is already open in this process: close() it first")
            self.status = ""  # passed, failed, error or cleanup-incomplete, once closed
            info, self._close = _start(cfg)
            try:
                super().__init__(info)
                from .runner import import_site_files
                import_site_files("ktest_actions", info.strs("actions"))
            except BaseException:
                self.status = self._close()
                raise
            _open = self
        atexit.register(self.close)

    def close(self) -> str:
        """Stop background work, undo the changes (newest first) and write the verdicts; returns the
        status. Closing twice does nothing."""
        global _open
        if not self.status:
            self.stop_background()
            try:
                self.save_notes()
            finally:
                self.status = self._close()
            _open = None
        return self.status

    def __enter__(self) -> "KtestClient":
        return self

    def __exit__(self, kind: type[BaseException] | None, value: BaseException | None, tb: TracebackType | None) -> None:
        self.close()


def _start(cfg: KtestConfig) -> tuple[Json, Callable[[], str]]:
    """Load the site, open a run dir and route SDK calls to its handlers: run.info and the closer."""
    from .engine import core
    from .engine._go import background, dumps, loads_numbers
    from .engine.ansible import Runner
    from .engine.journal import Journal
    from .engine.results import Results

    out = cfg.get("out") or cast("TextIO", sys.stdout)
    site = cfg.get("site") or _write_site(cfg)
    ctx = background()
    env = core.load_env(ctx, site, out)
    r = core.Run(env, "", core.Meta("session"), {}, core.Options(site_path=site, dry_run=cfg.get("dry_run", False), yes=cfg.get("yes", False), out=out))
    if not cfg.get("site"):
        r.cwd = os.getcwd()  # api.shell runs where Python runs, not in the results dir
    r.create_dir()
    log_file = open(os.path.join(r.dir, "log.txt"), "a", encoding="utf-8")  # noqa: SIM115 - closed by the closer
    r.log = core.Logger(out, log_file)
    r.ansible = Runner(env.site.ansible, r.log.prefixed(""))
    r.journal = Journal(os.path.join(r.dir, "undo.jsonl"))
    r.results = Results(r.dir)
    started = core.GoTime.now()
    control = tempfile.mkdtemp(prefix="ktest-")
    r.ssh.multiplex(control)
    r.log.printf(f"session {r.id}" + (" (DRY RUN: changes are logged, not made)" if cfg.get("dry_run") else ""))
    r.r.event("engine", "scenario.start", "", {"params": {}})
    methods = r.methods()

    def direct(method: str, params: Mapping[str, JSONInput]) -> JSONValue:
        # The same JSON round trip as over the socket, so results and errors are identical.
        result, error = core.dispatch(ctx, methods, method, loads_numbers(dumps(plain(params))))
        if error is not None:
            return {"error": {"code": error.code, "message": error.message}}
        # Engine side: Go-style numbers (json.Number); SDK side: plain JSON, as the socket client reads it.
        return {"result": json.loads(dumps(result))}

    def close() -> str:
        _rpc.direct = None
        try:
            r.r.event("engine", "scenario.end", "", None)
            cleanup = background().with_timeout(30 * 60)
            r.stop_all_observations(cleanup)
            if not r.collected:
                r.collect(cleanup)
            left = r.j.run_all(cleanup, r.undo, r.log.printf)
            verdicts = r.r.finish("session", started, left)
            core.print_verdicts(verdicts, r.log.write, r.dir)
            return str(verdicts["status"])
        finally:
            r.ssh.close_masters(r.nodes)
            shutil.rmtree(control, ignore_errors=True)
            log_file.close()

    _rpc.direct = direct
    try:
        return _rpc.call_obj("run.info"), close
    except BaseException:
        close()
        raise


def _write_site(cfg: KtestConfig) -> str:
    """The site file a session runs with, from the config: <results>/session.yaml."""
    import yaml

    from .engine.site import SiteError, inventory_nodes

    kubeconfig = cfg.get("kubeconfig") or os.environ.get("KUBECONFIG") or ""
    if not kubeconfig and os.path.exists(os.path.expanduser("~/.kube/config")):
        kubeconfig = "~/.kube/config"
    if not kubeconfig:
        raise SiteError("no kubeconfig: pass kubeconfig or set KUBECONFIG")

    def path(p: str) -> str:
        return os.path.abspath(os.path.expanduser(p))

    user = cfg.get("ssh_user", "")
    sudo = cfg.get("sudo", user != "root")
    ssh: dict[str, JSONValue] = {"become": "sudo" if sudo else ""}
    if user:
        ssh["user"] = user
    key = cfg.get("ssh_key")
    if isinstance(key, str):
        ssh["identity"] = path(key)
    if "known_hosts" in cfg:
        ssh["known_hosts"] = path(cfg["known_hosts"])
    if not cfg.get("strict_host_keys", True):
        ssh["strict_host_keys"] = False
    data: dict[str, JSONValue] = {"kubeconfig": path(kubeconfig), "ssh": ssh, "discover": True}
    nodes: dict[str, dict[str, JSONValue]] = {}
    inventory = cfg.get("inventory")
    if inventory:
        for n in inventory_nodes(path(inventory), cfg.get("group", "")):
            # Without ansible_host, the address is the inventory name, as Ansible connects.
            node: dict[str, JSONValue] = {"name": n.name, "address": n.address or n.name}
            if n.user:
                node["user"] = n.user
            if n.port:
                node["port"] = n.port
            if n.options:
                node["options"] = list(n.options)
            nodes[n.name] = node
        data["discover"] = False  # the inventory says which nodes; the cluster still says which are in it
        project = path(cfg["ansible_dir"]) if "ansible_dir" in cfg else os.path.dirname(path(inventory))
        data["ansible"] = {"project_dir": project, "inventory": path(inventory)}
    if isinstance(key, dict):
        for name, k in key.items():
            node = nodes.setdefault(name, {"name": name})
            options = node.get("options")
            node["options"] = [*(options if isinstance(options, list) else []), "IdentityFile=" + path(k)]
    if nodes:
        data["nodes"] = list(nodes.values())
    if "reboot" in cfg:
        data["backends"] = {"node.reboot": {"exec": {"command": cfg["reboot"]}}}
    if "actions" in cfg:
        data["actions"] = [path(a) for a in cfg["actions"]]
    if "vars" in cfg:
        data["vars"] = cfg["vars"]
    data["results"] = {"dir": "."}
    site = os.path.join(path(cfg.get("results", "ktest-runs")), "session.yaml")
    os.makedirs(os.path.dirname(site), exist_ok=True)
    with open(site, "w", encoding="utf-8") as f:
        f.write("# Written by KtestClient for its session; each run dir keeps a copy.\n")
        yaml.safe_dump(data, f, sort_keys=False)
    return site
