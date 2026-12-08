"""One scenario run: start the Python test as a child process, serve its SDK calls over
JSON-RPC, and on every exit path run collectors and the undo journal, then write the
verdicts (internal/engine/engine.go, handlers.go, observe.go, agentnode.go, rpc.go)."""

import hashlib
import io
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TextIO

from . import journal as undo
from ._go import (Context, GoTime, Number, Struct, loads_numbers, background, dumps, format_go_duration, parse_duration, run_command,
                  stamp)
from .ansible import AnsibleError, Runner
from .journal import Journal, UndoAction
from .kube import Client as KubeClient
from .kube import KubeError, ListOptions, Ref, count_states, decode, format_counts
from .results import EXIT_CODES, Results, print_verdicts, write_json
from .site import Node, Site, SiteError, load, resolve
from .ssh import Client as SSHClient
from .ssh import quote
from .summary import summarize

# Error codes beyond the JSON-RPC reserved range.
CODE_METHOD = -32601
CODE_PARAMS = -32602
CODE_FAILED = 1
CODE_GUARD = 2
CODE_CANCELLED = 3

KNOWN_CAPABILITIES = ["node.exec", "node.reboot", "cluster.apply", "ansible.play"]
SAMPLERS = ["cni_exec", "kube_proxy", "pressure", "xtables_lock"]
ARCHS = {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


class RPCError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def guard_error(message: str) -> RPCError:
    return RPCError(CODE_GUARD, message)


def params_error(message: str) -> RPCError:
    return RPCError(CODE_PARAMS, message)


# Set when a run was stopped by a signal, so a sweep stops instead of going on.
interrupted = threading.Event()


def ktest_home() -> str:
    """The ktest checkout: $KTEST_HOME (set by the ./ktest wrapper), else the one this engine is in."""
    home = os.environ.get("KTEST_HOME", "")
    if home:
        return home
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))
    return here if os.path.exists(os.path.join(here, "VERSION")) else ""


def version() -> str:
    home = ktest_home()
    try:
        with open(os.path.join(home, "VERSION"), encoding="utf-8") as f:
            return f.read().strip() + "-dev"
    except OSError:
        return "dev"


def go_os_error(op: str, path: str, e: OSError) -> str:
    """An os error as Go words it: "open /x: permission denied"."""
    text = e.strerror or str(e)
    return f"{op} {path}: {text[:1].lower()}{text[1:]}"


def is_local(path: str) -> bool:
    """filepath.IsLocal: a relative path that stays inside its directory."""
    if path == "" or os.path.isabs(path) or "\x00" in path:
        return False
    clean = os.path.normpath(path)
    return clean != ".." and not clean.startswith("../")


def truncate(s: str, n: int) -> str:
    return s if len(s) <= n else s[:n] + "..."


def compact(v: Any) -> str:
    return dumps(v)


# --- params -------------------------------------------------------------------------------------

@dataclass
class Meta:
    """What a scenario declares, as printed by `python -m ktest.runner describe`."""
    name: str
    doc: str = ""
    requires: list[str] = field(default_factory=list)
    params: dict[str, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> "Meta":
        return cls(str(raw.get("name") or ""), str(raw.get("doc") or ""), list(raw.get("requires") or []), dict(raw.get("params") or {}))

    def to_json(self) -> Struct:
        out = Struct(name=self.name)
        if self.doc:
            out["doc"] = self.doc
        if self.requires:
            out["requires"] = self.requires
        if self.params:
            specs: dict[str, Any] = {}
            for k, p in self.params.items():
                spec = Struct(type=str(p.get("type") or ""))
                if p.get("default") is not None:
                    spec["default"] = p["default"]
                spec["has_default"] = bool(p.get("has_default"))
                if p.get("choices"):
                    spec["choices"] = p["choices"]
                if p.get("doc"):
                    spec["doc"] = p["doc"]
                specs[k] = spec
            out["params"] = specs
        return out


class ParamError(Exception):
    pass


PARAM_TYPES = ["str", "int", "float", "bool", "duration"]


def _go_bool(raw: str) -> bool:
    if raw in ("1", "t", "T", "TRUE", "true", "True"):
        return True
    if raw in ("0", "f", "F", "FALSE", "false", "False"):
        return False
    raise ParamError(f'strconv.ParseBool: parsing "{raw}": invalid syntax')


def _go_int(raw: str) -> int:
    import re
    if not re.fullmatch(r"[+-]?[0-9]+", raw):
        raise ParamError(f'strconv.Atoi: parsing "{raw}": invalid syntax')
    return int(raw)


def _go_float(raw: str) -> float:
    import re
    if not re.fullmatch(r"[+-]?(inf|infinity|nan|[0-9_]*\.?[0-9_]*([eE][+-]?[0-9]+)?|0[xX][0-9a-fA-F_.]+([pP][+-]?[0-9]+)?)", raw, re.IGNORECASE) or raw in ("", "+", "-", "."):
        raise ParamError(f'strconv.ParseFloat: parsing "{raw}": invalid syntax')
    try:
        return float(raw.replace("_", ""))
    except ValueError:
        raise ParamError(f'strconv.ParseFloat: parsing "{raw}": invalid syntax') from None


def convert(typ: str, raw: str) -> Any:
    if typ == "int":
        return _go_int(raw)
    if typ == "float":
        return _go_float(raw)
    if typ == "bool":
        return _go_bool(raw)
    if typ == "duration":
        try:
            parse_duration(raw)
        except ValueError as e:
            raise ParamError(str(e)) from None
        return raw
    return raw


def _go_value(v: Any) -> str:
    """%v of a JSON value."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, list):
        return "[" + " ".join(_go_value(x) for x in v) + "]"
    if isinstance(v, float):
        from ._go import go_float
        return go_float(v)
    return str(v)


def resolve_params(meta: Meta, sets: list[str]) -> dict[str, Any]:
    """Fill declared defaults and convert --set key=value strings to the declared types."""
    given: dict[str, str] = {}
    for s in sets:
        key, sep, value = s.partition("=")
        if not sep:
            raise ParamError(f'--set "{s}": want key=value')
        if key not in meta.params:
            raise ParamError(f"--set {key}: scenario {meta.name} has no such param (has: {', '.join(sorted(meta.params))})")
        given[key] = value
    out: dict[str, Any] = {}
    for name, spec in meta.params.items():
        typ = str(spec.get("type") or "")
        if typ not in PARAM_TYPES:
            raise ParamError(f'param {name}: unknown type "{typ}"')
        if name in given:
            try:
                value = convert(typ, given[name])
            except ParamError as e:
                raise ParamError(f"param {name}: {e}") from None
        elif spec.get("has_default"):
            value = spec.get("default")
        else:
            raise ParamError(f"param {name} is required (--set {name}=...)")
        choices = spec.get("choices") or []
        if choices and not any(dumps(c) == dumps(value) for c in choices):
            raise ParamError(f"param {name}: {_go_value(value)} is not one of {_go_value(choices)}")
        out[name] = value
    return out


# --- paths ------------------------------------------------------------------------------------

def python() -> str:
    return os.environ.get("KTEST_PYTHON") or "python3"


def sdk_path() -> str:
    """sdk/python: $KTEST_HOME, else the one this engine was imported from."""
    paths = []
    home = os.environ.get("KTEST_HOME", "")
    if home:
        paths.append(os.path.join(home, "sdk", "python"))
    paths.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    paths.append(os.path.join(".", "sdk", "python"))
    for p in paths:
        if os.path.exists(os.path.join(p, "ktest", "__init__.py")):
            return os.path.abspath(p)
    return ""


def describe(ctx: Context, scenario: str) -> Meta:
    """The scenario's declared metadata, from the Python runner."""
    env = dict(os.environ, PYTHONPATH=sdk_path())
    done = run_command(ctx, [python(), "-m", "ktest.runner", "describe", scenario], env=env)
    if done.rc != 0:
        raise ParamError(f"describing {scenario}: {done.stderr.decode(errors='replace').strip()}")
    try:
        return Meta.from_json(json.loads(done.stdout))
    except ValueError as e:
        raise ParamError(f"describing {scenario}: {e}") from None


# --- logging -----------------------------------------------------------------------------------

class Logger:
    """Timestamped lines to the terminal and log.txt."""

    def __init__(self, *outs: TextIO) -> None:
        self._outs = outs
        self._lock = threading.Lock()

    def printf(self, message: str) -> None:
        self.line(message)

    def line(self, s: str) -> None:
        text = f"{time.strftime('%H:%M:%S')} {s.rstrip(chr(10))}\n"
        self.write(text)

    def write(self, text: str) -> None:
        with self._lock:
            for out in self._outs:
                out.write(text)
                out.flush()

    def prefixed(self, prefix: str) -> Callable[[str], None]:
        return lambda line: self.line(prefix + line)


# --- environment --------------------------------------------------------------------------------

@dataclass
class Env:
    site: Site
    kube: KubeClient | None
    ssh: SSHClient
    nodes: list[Node]


def load_env(ctx: Context, site_path: str, warn: TextIO) -> Env:
    """Load the site, connect to the cluster and resolve the nodes."""
    s = load(site_path)
    k = KubeClient(s.kubeconfig)
    discovered = k.discover_nodes(ctx)
    from .site import Discovered
    nodes, warnings = [], []
    try:
        nodes, warnings = resolve(s, [Discovered(d.name, d.internal_ip) for d in discovered])
    finally:
        for w in warnings:
            warn.write(f"warning: {w}\n")
    return Env(s, k, SSHClient(s.ssh), nodes)


# --- the run -----------------------------------------------------------------------------------

@dataclass
class Collector:
    name: str
    node: str
    cmd: str
    sudo: bool


@dataclass
class Segment:
    seq: int
    unit: str
    dir: str  # on the node
    undo_id: int
    boot: bool = False  # started by the armed boot unit


@dataclass
class Observation:
    id: int
    nodes: list[str]
    samplers: list[str]
    flags: list[str]
    max_age: float
    active: dict[str, Segment] = field(default_factory=dict)
    results: dict[str, list[Struct]] = field(default_factory=dict)


@dataclass
class PendingReboot:
    """A reboot between its start and the new boot ID."""
    via: str
    old: str
    requested: float  # wall clock
    deadline: float  # monotonic
    timeout: float
    paused: list[Observation]


@dataclass
class Options:
    site_path: str = ""
    scenario: str = ""
    sets: list[str] = field(default_factory=list)
    dry_run: bool = False
    yes: bool = False
    out: TextIO = sys.stdout


type Handler = Callable[[Context, dict[str, Any]], Any]


class Spec:
    """Decode RPC params like the Go engine: unknown fields are an error, missing ones are zero."""

    def __init__(self, struct: str, **fields: str) -> None:
        self.struct = struct
        self.fields = fields

    def decode(self, raw: Any) -> dict[str, Any]:
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise params_error(f"bad params: json: cannot unmarshal {_json_kind(raw)} into Go value of type {self.struct or 'struct'}")
        out: dict[str, Any] = {}
        lowered = {k.lower(): k for k in self.fields}
        for key, value in raw.items():
            name = key if key in self.fields else lowered.get(key.lower())
            if name is None:
                raise params_error(f'bad params: json: unknown field "{key}"')
            out[name] = self._check(name, self.fields[name], value)
        for name, kind in self.fields.items():
            if name not in out or out[name] is None:
                out[name] = _zero(kind)
        return out

    def _check(self, name: str, kind: str, value: Any) -> Any:
        if value is None:
            return None

        def text(v: Any) -> bool:
            return isinstance(v, str) and not isinstance(v, Number)

        ok = {
            "str": text(value),
            "bool": isinstance(value, bool),
            "optbool": isinstance(value, bool),
            "int": isinstance(value, Number),
            "optint": isinstance(value, Number),
            "float": isinstance(value, Number),
            "any": True,
            "map": isinstance(value, dict),
            "strmap": isinstance(value, dict) and all(text(v) for v in value.values()),
            "strlist": isinstance(value, list) and all(text(v) for v in value),
            "list": isinstance(value, list),
        }[kind]
        gotype = {"str": "string", "bool": "bool", "optbool": "bool", "int": "int", "optint": "int64", "float": "float64",
                  "map": "map[string]interface {}", "strmap": "string", "strlist": "string", "list": "[]interface {}"}.get(kind, "")
        if not ok:
            raise params_error(f"bad params: json: cannot unmarshal {_json_kind(value)} into Go struct field {self.struct}.{name} of type {gotype}")
        if kind == "float":
            return float(value)
        if kind in ("int", "optint"):
            try:
                return int(value)
            except ValueError:
                raise params_error(f"bad params: json: cannot unmarshal number {value} into Go struct field {self.struct}.{name} of type {gotype}") from None
        return value


def _zero(kind: str) -> Any:
    return {"str": "", "bool": False, "int": 0, "float": 0.0}.get(kind)


def _json_kind(v: Any) -> str:
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float, Number)):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    if isinstance(v, dict):
        return "object"
    return "null"


def duration_or(v: Any, fallback: float) -> float:
    """A duration param in seconds, or the fallback when it was not given."""
    if v is None:
        return fallback
    try:
        return parse_duration(v) / 1e9
    except ValueError as e:
        raise params_error(str(e)) from None


class Run:
    def __init__(self, env: Env, scenario: str, meta: Meta, params: dict[str, Any], opts: Options) -> None:
        self.scenario = scenario
        self.site = env.site
        self.nodes = env.nodes
        self.kube = env.kube
        self.ssh = env.ssh
        self.meta = meta
        self.params = params
        self.dry_run = opts.dry_run
        self.yes = opts.yes
        self.id = ""
        self.label = ""
        self.dir = ""
        self.log = Logger(opts.out)
        self.ansible = Runner(self.site.ansible, self.log.prefixed(""))
        self.journal: Journal | None = None
        self.results: Results | None = None
        self._lock = threading.Lock()
        self.disrupted: dict[str, bool] = {}
        self.reboots: dict[str, PendingReboot] = {}
        self.confirmed: dict[str, bool] = {}
        self.collectors: list[Collector] = []
        self.observations: list[Observation] = []
        self.agent_undo: dict[str, bool] = {}
        self.collected = False
        self.cwd = os.path.dirname(self.site.path)  # where local commands (t.shell) run
        self._inventory_once = threading.Lock()
        self._inventory: tuple[Struct | None, Exception | None] | None = None

    # --- setup ---

    @property
    def j(self) -> Journal:
        assert self.journal is not None
        return self.journal

    @property
    def r(self) -> Results:
        assert self.results is not None
        return self.results

    @property
    def k(self) -> KubeClient:
        if self.kube is None:
            raise RPCError(CODE_FAILED, "no cluster connection")
        return self.kube

    def check_requires(self) -> None:
        for capability in self.meta.requires:
            if capability not in KNOWN_CAPABILITIES:
                raise ParamError(f'scenario requires unknown capability "{capability}" (known: {", ".join(KNOWN_CAPABILITIES)})')
            if capability == "ansible.play":
                try:
                    Runner(self.site.ansible, lambda _: None).available()
                except AnsibleError as e:
                    raise ParamError(f"scenario requires ansible.play: {e}") from None

    def create_dir(self) -> None:
        suffix = secrets.token_hex(2)
        now = stamp()
        self.label = f"{now}-{suffix}"
        self.id = f"{now}-{self.meta.name}-{suffix}"
        self.dir = os.path.join(self.site.results.dir, self.id)
        os.makedirs(self.dir, exist_ok=True)
        latest = os.path.join(self.site.results.dir, "latest")
        try:
            os.remove(latest)
        except OSError:
            pass
        try:
            os.symlink(self.id, latest)
        except OSError:
            pass
        shutil.copyfile(self.site.path, os.path.join(self.dir, "site.yaml"))
        write_json(os.path.join(self.dir, "params.json"), self.params)
        write_json(os.path.join(self.dir, "run.json"), dict(  # a map in Go: sorted keys
            id=self.id, label=self.label, scenario=self.scenario, meta=self.meta.to_json(), site=self.site.path,
            cluster=self.kube.host if self.kube is not None else "", nodes=[n.to_json() for n in self.nodes],
            dry_run=self.dry_run, version=version(), started=GoTime.now().rfc3339()))

    def node(self, name: str) -> Node:
        for n in self.nodes:
            if n.name == name:
                return n
        raise params_error(f'unknown node "{name}"')

    # --- execute ---

    def execute(self, parent: Context) -> int:
        """Run the scenario child, then collectors and undo, and write the verdicts."""
        started = GoTime.now()
        self.log.printf(f"run {self.id}: scenario {self.meta.name} params {compact(self.params)}")
        if self.dry_run:
            self.log.printf("DRY RUN: changes are logged, not made")
        scenario_ctx = parent.child()
        cleanup_ctx = background()
        signals = {"count": 0}

        def on_signal(signum: int, frame: Any) -> None:
            signals["count"] += 1
            if signals["count"] == 1:
                interrupted.set()
                self.log.printf("interrupted: stopping the scenario, then collecting and undoing (signal again to abort cleanup)")
                scenario_ctx.cancel()
            else:
                self.log.printf("second signal: aborting cleanup")
                cleanup_ctx.cancel()

        previous = {s: signal.signal(s, on_signal) for s in (signal.SIGINT, signal.SIGTERM)}
        sock_dir = tempfile.mkdtemp(prefix="ktest-")
        try:
            sock = os.path.join(sock_dir, "rpc.sock")
            self.ssh.multiplex(sock_dir)
            server = RPCServer(scenario_ctx, sock, self.methods())
            server.start()
            self.r.event("engine", "scenario.start", "", {"params": self.params})
            try:
                self.run_child(scenario_ctx, sock)
            except RunError as e:
                self.r.error(str(e))
            self.r.event("engine", "scenario.end", "", None)
            # No handler may still be acting while cleanup runs.
            scenario_ctx.cancel()
            server.close()
            server.wait()
            cleanup = cleanup_ctx.with_timeout(30 * 60)
            self.stop_all_observations(cleanup)
            with self._lock:
                collected = self.collected
            if not collected:
                self.collect(cleanup)
            left = self.j.run_all(cleanup, self.undo, self.log.printf)
            try:
                verdicts = self.r.finish(self.meta.name, started, left)
            except OSError as e:
                self.log.printf(f"writing verdicts: {e}")
                raise
            print_verdicts(verdicts, self.log.write, self.dir)
            return EXIT_CODES[str(verdicts["status"])]
        finally:
            self.ssh.close_masters(self.nodes)
            shutil.rmtree(sock_dir, ignore_errors=True)
            for s, h in previous.items():
                signal.signal(s, h)

    def run_child(self, ctx: Context, sock: str) -> None:
        """`python3 -m ktest.runner run <scenario>` with the SDK on PYTHONPATH."""
        env = dict(os.environ, PYTHONPATH=sdk_path(), PYTHONUNBUFFERED="1", KTEST_SOCKET=sock, KTEST_RUN_DIR=self.dir)
        out = self.log.prefixed("scenario| ")
        try:
            proc = subprocess.Popen([python(), "-m", "ktest.runner", "run", self.scenario], env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, process_group=0)
        except OSError as e:
            raise RunError(f"starting scenario: {e}") from None

        def pump() -> None:
            assert proc.stdout is not None
            for raw in proc.stdout:
                out(raw.decode(errors="replace").rstrip("\n"))

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        while True:
            try:
                proc.wait(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                if ctx.err() is not None:
                    _killpg(proc.pid, signal.SIGTERM)
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        _killpg(proc.pid, signal.SIGKILL)
                        proc.wait()
                    reader.join()
                    raise RunError("interrupted: the scenario was stopped before it finished")
        reader.join()
        rc = proc.returncode
        if rc == 3:  # the runner already reported the failure (run.error)
            return
        if rc != 0:
            raise RunError(f"scenario exited with code {rc if rc > 0 else -1}")

    def collect(self, ctx: Context) -> None:
        """The registered and default collectors; failures are logged, never fatal."""
        self.log.printf("collecting")
        directory = os.path.join(self.dir, "collect")
        cluster = os.path.join(directory, "cluster")
        os.makedirs(cluster, exist_ok=True)
        if self.kube is not None:
            for name, opts in (("nodes.json", ListOptions("v1", "Node")), ("pods.json", ListOptions("v1", "Pod", all_namespaces=True)),
                               ("events.json", ListOptions("v1", "Event", all_namespaces=True))):
                try:
                    items = self.kube.list(ctx, opts)
                except KubeError as e:
                    self.log.printf(f"collector {name} failed: {e}")
                    continue
                write_json(os.path.join(cluster, name), items)
        with self._lock:
            collectors = list(self.collectors)
        slots: dict[str, threading.Semaphore] = {}  # at most 4 collectors at a time per node
        threads = []
        for c in collectors:
            slot = slots.setdefault(c.node, threading.Semaphore(4))

            def one(c: Collector = c, slot: threading.Semaphore = slot) -> None:
                with slot:
                    try:
                        n = self.node(c.node)
                    except RPCError as e:
                        self.log.printf(f"collector {c.node}/{c.name}: {e}")
                        return
                    path = os.path.join(directory, c.node, c.name)
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    try:
                        res = self.ssh.run(ctx.with_timeout(300), n, c.cmd, c.sudo)
                    except Exception as e:
                        self.log.printf(f"collector {c.node}/{c.name} failed: {e}")
                        _write(path + ".error", str(e) + "\n")
                        return
                    _write(path, res.stdout)
                    if res.rc != 0 or res.stderr:
                        _write(path + ".stderr", f"rc={res.rc}\n{res.stderr}")

            th = threading.Thread(target=one)
            th.start()
            threads.append(th)
        for th in threads:
            th.join()

    # --- RPC methods ---

    def methods(self) -> dict[str, Handler]:
        return {
            "run.info": self.rpc_info, "run.error": self.rpc_error, "log": self.rpc_log, "event": self.rpc_event,
            "check": self.rpc_check, "artifact.write": self.rpc_artifact, "collect.register": self.rpc_collect,
            "nodes.list": self.rpc_nodes, "inventory.get": self.rpc_inventory, "node.exec": self.rpc_exec,
            "node.boot_id": self.rpc_boot_id, "node.reboot": self.rpc_reboot, "node.reboot.begin": self.rpc_reboot_begin,
            "node.reboot.end": self.rpc_reboot_end, "k8s.apply": self.rpc_apply, "k8s.get": self.rpc_get,
            "k8s.list": self.rpc_list, "k8s.patch": self.rpc_patch, "k8s.delete": self.rpc_delete,
            "ansible.play": self.rpc_play, "undo.run": self.rpc_undo_run, "undo.release": self.rpc_undo_release,
            "wait.node_ready": self.rpc_wait_node_ready, "wait.pods_settled": self.rpc_wait_pods_settled,
            "observe.start": self.rpc_observe_start, "observe.stop": self.rpc_observe_stop, "k8s.logs": self.rpc_logs,
            "metric": self.rpc_metric, "local.exec": self.rpc_local_exec, "health.report": self.rpc_health_report,
            "collect.run": self.rpc_collect_run, "run.status": self.rpc_run_status,
        }

    def rpc_info(self, ctx: Context, raw: dict[str, Any]) -> Any:
        return {"run_id": self.id, "run_label": self.label, "vars": self.site.vars, "health": self.site.health,
                "actions": self.site.actions, "run_dir": self.dir, "scenario": self.meta.name, "params": self.params,
                "dry_run": self.dry_run}

    def rpc_error(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("", message="str").decode(raw)
        self.r.error(p["message"])

    def rpc_log(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("", message="str").decode(raw)
        self.log.printf(p["message"])

    def rpc_event(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("", name="str", node="str", attrs="map").decode(raw)
        self.r.event("scenario", p["name"], p["node"], p["attrs"])

    def rpc_check(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("", name="str", ok="bool", severity="str", node="str", evidence="any").decode(raw)
        severity = p["severity"] or "fail"
        if severity not in ("fail", "warn"):
            raise params_error("severity must be fail or warn")
        verdict = self.r.check(p["name"], p["ok"], severity, p["node"], p["evidence"])
        self.log.printf(f"check {verdict}: {p['name']}")
        return {"verdict": verdict}

    def rpc_artifact(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("", name="str", content="str").decode(raw)
        if not is_local(p["name"]):
            raise params_error("artifact name must be a relative path inside the run dir")
        path = os.path.join(self.dir, "artifacts", os.path.normpath(p["name"]))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(p["content"])
        except OSError as e:
            raise RPCError(CODE_FAILED, go_os_error("open", path, e)) from None
        return {"path": path}

    def rpc_collect(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("collector", name="str", node="str", cmd="str", sudo="bool").decode(raw)
        self.node(p["node"])
        if not is_local(p["name"]):
            raise params_error("collector name must be a relative path")
        with self._lock:
            self.collectors.append(Collector(p["name"], p["node"], p["cmd"], p["sudo"]))

    def rpc_nodes(self, ctx: Context, raw: dict[str, Any]) -> Any:
        return [n.to_json() for n in self.nodes]

    def rpc_inventory(self, ctx: Context, raw: dict[str, Any]) -> Any:
        """Node groups and vars from the site's Ansible inventory, read on first use."""
        with self._inventory_once:
            if self._inventory is None:
                try:
                    self._inventory = (self.ansible.inventory(ctx), None)
                except AnsibleError as e:
                    self._inventory = (None, e)
        value, err = self._inventory
        if err is not None:
            raise err
        return value

    def rpc_exec(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("execParams", node="str", cmd="str", sudo="optbool", timeout="any", stdin="str", readonly="bool", undo="str").decode(raw)
        n = self.node(p["node"])
        sudo = p["sudo"] is None or p["sudo"]
        timeout = duration_or(p["timeout"], 60)
        if not p["readonly"]:
            self.r.event("engine", "node.exec", n.name, {"cmd": truncate(p["cmd"], 300)})
            if self.dry_run:
                self.log.printf(f"DRY RUN exec on {n.name}: {truncate(p['cmd'], 300)}")
                return {"rc": 0, "stdout": "", "stderr": "", "dry_run": True}
        undo_id = 0
        if p["undo"]:
            undo_id = self.j.push(f"exec on {n.name}: {truncate(p['undo'], 200)}", undo.exec_(n.name, p["undo"], sudo))
        res = self.ssh.run(ctx.with_timeout(timeout), n, p["cmd"], sudo, p["stdin"])
        return {"rc": res.rc, "stdout": res.stdout, "stderr": res.stderr, "duration": res.duration, "undo_id": undo_id}

    def rpc_boot_id(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("", node="str").decode(raw)
        n = self.node(p["node"])
        return {"boot_id": self.ssh.boot_id(ctx.with_timeout(30), n)}

    def confirm(self, capability: str, node: str) -> None:
        """Ask on the terminal before a capability guarded by require_confirm."""
        if self.yes or capability not in (self.site.guards.require_confirm or []):
            return
        key = f"{capability}/{node}"
        with self._lock:
            if self.confirmed.get(key):
                return
        try:
            tty = open("/dev/tty", "r+", encoding="utf-8")  # noqa: SIM115
        except OSError:
            raise guard_error(f"{capability} on {node} needs confirmation and there is no terminal: pass --yes") from None
        with tty:
            tty.write(f"\n>>> {capability} on node {node}. Proceed? [y/N] ")
            tty.flush()
            words = tty.readline().split()
        answer = words[0] if words else ""
        if answer not in ("y", "Y", "yes"):
            raise guard_error(f"{capability} on {node} was not confirmed")
        with self._lock:
            self.confirmed[key] = True

    # --- reboots ---

    def disrupt(self, n: Node, capability: str) -> None:
        """Mark a node disrupted (max_disrupted), until a wait.node_ready on it succeeds."""
        with self._lock:
            if not self.disrupted.get(n.name) and len(self.disrupted) >= self.site.guards.max_disrupted:
                raise guard_error(f"{capability} on {n.name} refused: {len(self.disrupted)} node(s) already disrupted (guards.max_disrupted={self.site.guards.max_disrupted})")
            self.disrupted[n.name] = True

    def rpc_reboot(self, ctx: Context, raw: dict[str, Any]) -> Any:
        """Reboot through the site's node.reboot backend."""
        backend = self.site.backends["node.reboot"]
        n, pending, dry = self.start_reboot(ctx, raw, backend.name)
        if pending is None:
            return dry
        try:
            if backend.name == "ssh":
                self.ssh.issue_reboot(ctx.with_timeout(60), n)
            elif backend.name == "ansible":
                assert backend.ansible is not None
                self.ansible.play(ctx.with_deadline(pending.deadline), backend.ansible.play, n.name, backend.ansible.vars, None)
            elif backend.name == "exec":
                assert backend.exec_command is not None
                res = self.local_run(ctx.with_deadline(pending.deadline), backend.exec_command,
                                     {"KTEST_NODE": n.name, "KTEST_NODE_ADDRESS": n.address, "KTEST_BOOT_ID": pending.old}, True)
                if res["rc"] != 0:
                    raise RunError(f"rc={res['rc']}")
            else:
                raise RunError(f'unknown node.reboot backend "{backend.name}"')
        except (RPCError, RunError, AnsibleError, OSError, Exception) as e:
            self.abandon_reboot(ctx, n, pending, str(e))
            raise RunError(f"reboot of {n.name} via {backend.name}: {e}") from None
        return self.await_reboot(ctx, n, pending)

    def rpc_reboot_begin(self, ctx: Context, raw: dict[str, Any]) -> Any:
        """Start a reboot that a site action issues; node.reboot.end waits for the new boot ID."""
        n, pending, dry = self.start_reboot(ctx, raw, "")
        if pending is None:
            return dry
        with self._lock:
            if n.name in self.reboots:
                raise params_error(f"a reboot of {n.name} is already in progress")
            self.reboots[n.name] = pending
        return {"boot_id": pending.old}

    def rpc_reboot_end(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("rebootParams", node="str", timeout="any", via="str", error="str").decode(raw)
        if self.dry_run:
            return {"dry_run": True}
        n = self.node(p["node"])
        with self._lock:
            pending = self.reboots.pop(n.name, None)
        if pending is None:
            raise params_error(f"no reboot of {n.name} was begun")
        if p["error"]:
            self.abandon_reboot(ctx, n, pending, p["error"])
            return None
        return self.await_reboot(ctx, n, pending)

    def start_reboot(self, ctx: Context, raw: dict[str, Any], backend: str) -> tuple[Node, PendingReboot | None, Any]:
        """Check the guards, note the boot ID, pause observations of the node. In --dry-run only
        the dry-run result."""
        p = Spec("rebootParams", node="str", timeout="any", via="str", error="str").decode(raw)
        n = self.node(p["node"])
        timeout = duration_or(p["timeout"], 15 * 60)
        via = f"action {p['via']}" if p["via"] else backend
        if self.dry_run:
            self.log.printf(f"DRY RUN reboot {n.name} via {via}")
            return n, None, {"dry_run": True}
        self.confirm("node.reboot", n.name)
        self.disrupt(n, "node.reboot")
        try:
            old = self.ssh.boot_id(ctx.with_timeout(30), n)
        except Exception as e:
            raise RunError(f"reading boot ID before the reboot: {e}") from None
        pending = PendingReboot(via, old, time.time(), time.monotonic() + timeout, timeout, [])
        self.log.printf(f"rebooting {n.name} via {via} (boot_id {old})")
        self.r.event("engine", "reboot.requested", n.name, {"backend": via, "boot_id": old})
        pending.paused = self.before_reboot(ctx, n)
        return n, pending, None

    def abandon_reboot(self, ctx: Context, n: Node, pending: PendingReboot, reason: str) -> None:
        """A reboot that was never issued: observations continue in this boot."""
        self.r.event("engine", "reboot.failed", n.name, {"backend": pending.via, "error": truncate(reason, 300)})
        self.after_reboot(ctx, n, pending.paused)

    def await_reboot(self, ctx: Context, n: Node, pending: PendingReboot) -> Any:
        """Succeeds only when the node answers with a different boot ID."""
        issued = GoTime.now()
        self.r.event("engine", "reboot.issued", n.name, None)
        down: GoTime | None = None
        first = True
        while True:
            if time.monotonic() > pending.deadline:
                raise RunError(f"reboot of {n.name}: boot ID still {pending.old} after {format_go_duration(round(pending.timeout) * 1_000_000_000)} (down seen: {'true' if down else 'false'})")
            # Check before sleeping: an exec, ansible or action backend returns once the node is back,
            # and the clock of "N s after the reboot" starts when the new boot ID is first seen.
            if not first:
                e = ctx.sleep(3)
                if e is not None:
                    raise RunError(str(e))
            first = False
            try:
                bid = self.ssh.boot_id(ctx.with_timeout(15), n)
            except Exception:
                if down is None:
                    down = GoTime.now()
                    self.r.event("engine", "node.unreachable", n.name, None)
                    self.log.printf(f"{n.name} is down")
                continue
            if bid != pending.old:
                up = GoTime.now()
                self.r.event("engine", "node.booted", n.name, {"boot_id": bid})
                self.log.printf(f"{n.name} is back with boot_id {bid}, {up.seconds() - pending.requested:.0f}s after the reboot was requested")
                self.after_reboot(ctx, n, pending.paused)
                return {"node": n.name, "old_boot_id": pending.old, "new_boot_id": bid, "issued_at": issued,
                        "down_at": down, "up_at": up}

    # --- cluster ---

    def rpc_apply(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("", manifest="str", undo="optbool").decode(raw)
        with_undo = p["undo"] is None or p["undo"]
        try:
            objs = decode(p["manifest"])
        except KubeError as e:
            raise params_error(str(e)) from None
        refs: list[Struct] = []
        undo_ids: list[int] = []
        for obj in objs:
            ref = self.k.ref_of(ctx, obj)
            if with_undo:
                owner, exists = self.k.owner(ctx, ref)
                if exists and owner != self.label:
                    raise guard_error(f"{ref} already exists and was not created by this run; undo would delete it. Pass undo=False to change it without undo")
            self.r.event("engine", "k8s.apply", "", {"ref": str(ref)})
            if self.dry_run:
                self.log.printf(f"DRY RUN apply {ref}")
                refs.append(ref.to_json())
                continue
            if with_undo:
                undo_ids.append(self.j.push(f"delete {ref}", undo.k8s_delete(ref.to_json())))
            self.k.apply(ctx, obj, self.label if with_undo else "")
            refs.append(ref.to_json())
        return {"refs": refs, "undo_ids": undo_ids}

    def rpc_get(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("Ref", api_version="str", kind="str", namespace="str", name="str").decode(raw)
        return {"object": self.k.get(ctx, Ref(p["api_version"], p["kind"], p["name"], p["namespace"]))}

    def rpc_list(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("ListOptions", api_version="str", kind="str", namespace="str", all_namespaces="bool", label_selector="str",
                 field_selector="str").decode(raw)
        return {"items": self.k.list(ctx, ListOptions(p["api_version"], p["kind"], p["namespace"], p["all_namespaces"],
                                                      p["label_selector"], p["field_selector"]))}

    def _ref(self, raw: Any) -> Ref:
        p = Spec("Ref", api_version="str", kind="str", namespace="str", name="str").decode(raw)
        return Ref(p["api_version"], p["kind"], p["name"], p["namespace"])

    def rpc_patch(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("", ref="map", type="str", patch="any", undo_patch="any").decode(raw)
        ref = self._ref(p["ref"])
        patch_type = p["type"] or "merge"
        self.r.event("engine", "k8s.patch", "", {"ref": str(ref), "patch": p["patch"]})
        if self.dry_run:
            self.log.printf(f"DRY RUN patch {ref}: {compact(p['patch'])}")
            return {"dry_run": True}
        undo_id = 0
        if p["undo_patch"] is not None:
            undo_id = self.j.push(f"patch {ref} back", undo.k8s_patch(ref.to_json(), patch_type, p["undo_patch"]))
        self.k.patch(ctx, ref, patch_type, p["patch"])
        return {"undo_id": undo_id}

    def rpc_delete(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("", ref="map", wait="any").decode(raw)
        ref = self._ref(p["ref"])
        wait = duration_or(p["wait"], 0)
        self.r.event("engine", "k8s.delete", "", {"ref": str(ref)})
        if self.dry_run:
            self.log.printf(f"DRY RUN delete {ref}")
            return {"dry_run": True}
        self.k.delete(ctx, ref, wait)

    def rpc_play(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("", play="str", limit="str", vars="map", undo_play="str", undo_limit="str", undo_vars="map", env="strmap").decode(raw)
        self.ansible.available()
        path = self.ansible.resolve(p["play"])
        if not os.path.exists(path):
            raise params_error(f"play {p['play']}: stat {path}: no such file or directory")
        self.r.event("engine", "ansible.play", p["limit"], {"play": p["play"], "vars": p["vars"]})
        if self.dry_run:
            self.log.printf(f"DRY RUN play {p['play']} limit={p['limit']} vars={compact(p['vars'])}")
            return {"dry_run": True}
        undo_id = 0
        if p["undo_play"] or p["undo_vars"] is not None:
            play = p["undo_play"] or p["play"]
            limit = p["undo_limit"] or p["limit"]
            undo_id = self.j.push(f"play {play} limit={limit} vars={compact(p['undo_vars'])}", undo.ansible(play, limit, p["undo_vars"], p["env"]))
        self.ansible.play(ctx, p["play"], p["limit"], p["vars"], p["env"])
        return {"undo_id": undo_id}

    def rpc_undo_run(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("", id="int").decode(raw)
        self.j.run_one(ctx, p["id"], self.undo)

    def rpc_undo_release(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("", id="int").decode(raw)
        self.j.release(p["id"])

    def undo(self, ctx: Context, a: UndoAction) -> None:
        """Perform one journalled undo action."""
        if a.get("k8s_delete"):
            self.k.delete(ctx, Ref.from_json(a["k8s_delete"]), 300)
        elif a.get("k8s_patch"):
            body = a["k8s_patch"]
            self.k.patch(ctx, Ref.from_json(body.get("ref") or {}), str(body.get("type") or ""), body.get("patch"))
        elif a.get("ansible"):
            body = a["ansible"]
            self.ansible.play(ctx, str(body.get("play") or ""), str(body.get("limit") or ""), body.get("vars"), body.get("env"))
        elif a.get("exec"):
            body = a["exec"]
            n = self.node(str(body.get("node") or ""))
            res = self.ssh.run(ctx.with_timeout(300), n, str(body.get("cmd") or ""), bool(body.get("sudo")))
            if res.rc != 0:
                raise RunError(f"rc={res.rc} {truncate(res.stderr, 500)}")
        else:
            raise RunError("empty undo action")

    # --- waits ---

    def rpc_wait_node_ready(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("", node="str", boot_id="str", timeout="any").decode(raw)
        n = self.node(p["node"])
        timeout = duration_or(p["timeout"], 600)
        start = time.monotonic()
        last: Any = None
        while True:
            try:
                st = self.k.node_status(ctx, n.name)
            except KubeError as e:
                last = str(e)
            else:
                last = st.to_json()
                if st.ready and (not p["boot_id"] or st.boot_id == p["boot_id"]):
                    with self._lock:
                        self.disrupted.pop(n.name, None)
                    self.r.event("engine", "node.ready", n.name, {"boot_id": st.boot_id})
                    return {"ok": True, "elapsed": time.monotonic() - start, "state": last}
            if time.monotonic() - start > timeout:
                return {"ok": False, "elapsed": time.monotonic() - start, "state": last}
            e = ctx.sleep(2)
            if e is not None:
                raise RunError(str(e))

    def rpc_wait_pods_settled(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("", node="str", namespace="str", timeout="any", interval="any").decode(raw)
        n = self.node(p["node"])
        timeout = duration_or(p["timeout"], 600)
        interval = duration_or(p["interval"], 5)
        start = time.monotonic()
        while True:
            state: dict[str, Any] = {}
            settled = False
            try:
                states = self.k.pods_on_node(ctx, n.name, p["namespace"])
            except KubeError as e:
                state["error"] = str(e)
            else:
                unsettled = [s for s in states if not s.settled]
                settled = not unsettled
                counts = count_states(states)
                state["counts"] = counts
                state["summary"] = format_counts(counts)
                state["unsettled"] = [s.to_json() for s in unsettled[:20]]
                state["pods"] = len(states)
            if settled:
                self.r.event("engine", "pods.settled", n.name, {"pods": state["pods"]})
                return {"ok": True, "elapsed": time.monotonic() - start, "state": state}
            if time.monotonic() - start > timeout:
                return {"ok": False, "elapsed": time.monotonic() - start, "state": state}
            e = ctx.sleep(interval)
            if e is not None:
                raise RunError(str(e))

    def rpc_logs(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("", namespace="str", pod="str", container="str", previous="bool", since="any", tail="optint").decode(raw)
        since = duration_or(p["since"], 0)
        return {"text": self.k.logs(ctx, p["namespace"], p["pod"], p["container"], p["previous"], since, p["tail"])}

    def rpc_metric(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("Metric", name="str", value="float", unit="str", node="str", ts="any").decode(raw)
        if not p["name"]:
            raise params_error("metric needs a name")
        self.r.metric(p["name"], p["value"], p["unit"], p["node"])

    # --- local commands ---

    def local_run(self, ctx: Context, cmd: str, env: dict[str, str] | None, stream: bool) -> Struct:
        """sh -c cmd on the runner, in the site file's directory; with stream every line also
        goes to the run log."""
        environ = dict(os.environ)
        environ.update(env or {})
        on_line = self.log.prefixed("local| ") if stream else None
        done = run_command(ctx, ["sh", "-c", cmd], cwd=self.cwd, env=environ, on_line=on_line)
        rc = done.rc if done.rc >= 0 else -1
        return Struct(rc=rc, stdout=done.stdout.decode(errors="replace"), stderr=done.stderr.decode(errors="replace"), duration=done.duration)

    def rpc_local_exec(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("", cmd="str", timeout="any", readonly="bool", env="strmap", stream="bool").decode(raw)
        timeout = duration_or(p["timeout"], 60)
        if not p["readonly"]:
            self.r.event("engine", "local.exec", "", {"cmd": truncate(p["cmd"], 300)})
            if self.dry_run:
                self.log.printf(f"DRY RUN local: {truncate(p['cmd'], 300)}")
                return Struct(rc=0, stdout="", stderr="", duration=0.0)
        return self.local_run(ctx.with_timeout(timeout), p["cmd"], p["env"], p["stream"])

    def rpc_health_report(self, ctx: Context, raw: dict[str, Any]) -> Any:
        from .results import health_finding
        p = Spec("", phase="str", findings="list").decode(raw)
        self.r.health([health_finding(f, p["phase"]) for f in p["findings"] or []])

    def rpc_collect_run(self, ctx: Context, raw: dict[str, Any]) -> Any:
        """Run the collectors now (before recovery changes the state they should capture)."""
        with self._lock:
            already = self.collected
            self.collected = True
        if not already:
            self.collect(ctx)

    def rpc_run_status(self, ctx: Context, raw: dict[str, Any]) -> Any:
        failed, errors = self.r.counts()
        return {"failed_checks": failed, "errors": errors}

    # --- observations ---

    def rpc_observe_start(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("", nodes="strlist", samplers="strlist", options="map", max_duration="any").decode(raw)
        o = Spec("observeOptions", lock_file="str", lock_every="any", exec_every="any", cni_bin_dir="str", watch="strlist",
                 metrics_url="str").decode(p["options"])
        samplers = [str(x) for x in p["samplers"] or []]
        nodes = [str(x) for x in p["nodes"] or []]
        for s in samplers:
            if s not in SAMPLERS:
                raise params_error(f'unknown sampler "{s}" (known: {", ".join(SAMPLERS)})')
        if not samplers or not nodes:
            raise params_error("observe needs nodes and samplers")
        max_age = duration_or(p["max_duration"], 6 * 3600)
        flags: list[str] = []

        def add(name: str, value: str) -> None:
            if value:
                flags.append(f"--{name}={value}")

        add("lock-file", o["lock_file"])
        add("cni-bin-dir", o["cni_bin_dir"])
        add("metrics-url", o["metrics_url"])
        add("watch", ",".join(o["watch"] or []))
        for name, value in (("lock-every", o["lock_every"]), ("exec-every", o["exec_every"])):
            if value is None:
                continue
            try:
                add(name, format_go_duration(parse_duration(value)))
            except ValueError as e:
                raise params_error(str(e)) from None
        with self._lock:
            obs = Observation(len(self.observations) + 1, nodes, samplers, flags, max_age)
            self.observations.append(obs)
        if self.dry_run:
            self.log.printf(f"DRY RUN observe {','.join(samplers)} on {','.join(nodes)}")
            return {"id": obs.id}
        for name in nodes:
            n = self.node(name)
            try:
                self.start_segment(ctx, obs, n)
            except Exception as e:
                raise RunError(f"observe on {name}: {e}") from None
        self.r.event("engine", "observe.start", "", {"id": obs.id, "samplers": samplers, "nodes": nodes})
        return {"id": obs.id}

    def rpc_observe_stop(self, ctx: Context, raw: dict[str, Any]) -> Any:
        p = Spec("", id="int").decode(raw)
        with self._lock:
            obs = self.observations[p["id"] - 1] if 1 <= p["id"] <= len(self.observations) else None
        if obs is None:
            raise params_error(f"no observation {p['id']}")
        self.stop_observation(ctx, obs)
        self.r.event("engine", "observe.stop", "", {"id": obs.id})
        return {"nodes": obs.results}

    def stop_observation(self, ctx: Context, obs: Observation) -> None:
        for name in obs.nodes:
            if name not in obs.active:
                continue
            try:
                n = self.node(name)
            except RPCError:
                continue
            self.stop_segment(ctx, obs, n)

    def node_dir(self) -> str:
        """Everything of a run on a node: /run/ktest/<run>, a tmpfs (gone after a reboot)."""
        return "/run/ktest/" + self.id

    def boot_dir(self) -> str:
        return "/var/lib/ktest/" + self.id

    def start_segment(self, ctx: Context, obs: Observation, n: Node) -> None:
        """The samplers as a transient unit, capped by RuntimeMaxSec so a runner that dies never
        leaves them running."""
        path = self.ensure_agent(ctx, n)
        seq = len(obs.results.get(n.name, [])) + 1
        unit = f"ktest-agent-{self.id}-o{obs.id}-s{seq}"
        directory = f"{self.node_dir()}/o{obs.id}-s{seq}"
        undo_id = self.j.push(f"stop {unit} on {n.name}", undo.exec_(n.name, f"systemctl stop {unit} 2>/dev/null; true", True))
        cmd = (f"systemd-run --quiet --collect --unit={unit} --property=RuntimeMaxSec={int(obs.max_age)} {path} sample "
               f"--out={directory} --samplers={','.join(obs.samplers)} {quote_all(obs.flags)}")
        res = self.ssh.run(ctx.with_timeout(30), n, cmd, True)
        if res.rc != 0:
            raise RunError(f"starting {unit}: rc={res.rc} {res.stderr.strip()}")
        obs.active[n.name] = Segment(seq, unit, directory, undo_id)

    def stop_segment(self, ctx: Context, obs: Observation, n: Node) -> None:
        """Stop a node's samplers, pull and summarize their data."""
        s = obs.active.pop(n.name)
        local = os.path.join("series", n.name, f"o{obs.id}-s{s.seq}")
        result = Struct(seq=s.seq, boot_id="", from_boot=s.boot, started=0.0, stopped=0.0, path=local, summaries={})
        errors: dict[str, str] = {}
        err: str | None = None
        try:
            res = self.ssh.run(ctx.with_timeout(30), n, f"systemctl stop {s.unit} 2>/dev/null; test -d {s.dir}", True)
            if res.rc == 0:
                _release(self.j, s.undo_id)
                self.pull_dir(ctx, n, s.dir, os.path.join(self.dir, local))
            else:
                err = "no data on the node (it rebooted without the engine knowing?)"
        except Exception as e:
            err = str(e)
        if err is not None:
            errors["segment"] = err
            self.log.printf(f"observe {obs.id} on {n.name}: segment {s.seq} lost: {err}")
        else:
            self.summarize(result, errors, os.path.join(self.dir, local), obs.samplers)
        if errors:
            result["errors"] = errors
        obs.results.setdefault(n.name, []).append(result)

    def summarize(self, result: Struct, errors: dict[str, str], directory: str, samplers: list[str]) -> None:
        meta: dict[str, Any] = {}
        try:
            with open(os.path.join(directory, "meta.json"), encoding="utf-8") as f:
                meta = json.load(f) or {}
        except (OSError, ValueError):
            pass
        result["boot_id"] = str(meta.get("boot_id") or "")
        result["started"] = float(meta.get("started") or 0)
        result["stopped"] = float(meta.get("stopped") or 0)
        summaries: dict[str, Any] = result["summaries"]
        for s in samplers:
            try:
                with open(os.path.join(directory, s + ".error"), encoding="utf-8", errors="replace") as f:
                    errors[s] = f.read().strip()
            except OSError:
                pass
            try:
                with open(os.path.join(directory, s + ".jsonl"), "rb") as f:
                    data = f.read()
            except OSError:
                continue
            summaries[s] = summarize(s, data)

    def before_reboot(self, ctx: Context, n: Node) -> list[Observation]:
        """Stop and pull the node's running segments and arm a one-boot sampler for each."""
        with self._lock:
            paused = [o for o in self.observations if n.name in o.active]
        for o in paused:
            self.stop_segment(ctx, o, n)
            try:
                self.arm_boot_sampler(ctx, o, n)
            except Exception as e:
                self.log.printf(f"observe {o.id}: arming the boot sampler on {n.name} failed ({e}); observing resumes once SSH is back")
        return paused

    def after_reboot(self, ctx: Context, n: Node, paused: list[Observation]) -> None:
        """Adopt the armed boot sampler of each paused observation, or start a new segment."""
        for o in paused:
            seq = len(o.results.get(n.name, [])) + 1
            unit = self.boot_unit(o)
            try:
                res = self.ssh.run(ctx.with_timeout(30), n, "systemctl is-active " + unit, True)
                active = res.stdout.strip() == "active"
            except Exception:
                active = False
            if active:
                o.active[n.name] = Segment(seq, unit, f"{self.node_dir()}/boot-o{o.id}", 0, True)
                self.log.printf(f"observe {o.id} on {n.name}: boot sampler running since early boot")
                continue
            self.log.printf(f"observe {o.id} on {n.name}: boot sampler did not run; starting samplers now")
            try:
                self.start_segment(ctx, o, n)
            except Exception as e:
                self.log.printf(f"observe {o.id} on {n.name}: {e}")

    def boot_unit(self, o: Observation) -> str:
        return f"ktest-boot-{self.id}-o{o.id}.service"

    def arm_boot_sampler(self, ctx: Context, o: Observation, n: Node) -> None:
        """A unit that runs the samplers from early in the next boot, before containerd and kubelet,
        for one boot only (an arm file its first start deletes; RuntimeMaxSec; undo removes it)."""
        self.ensure_agent(ctx, n)
        unit = self.boot_unit(o)
        directory = self.boot_dir()
        unit_file = "/etc/systemd/system/" + unit
        cleanup = f"systemctl disable --now {unit} 2>/dev/null; rm -f {unit_file}; rm -rf {directory}; systemctl daemon-reload; true"
        self.j.push(f"remove boot sampler {unit} from {n.name}", undo.exec_(n.name, cleanup, True))
        body = f"""[Unit]
Description=ktest boot sampler for run {self.id} (one boot only)
DefaultDependencies=no
After=local-fs.target
Before=containerd.service kubelet.service
ConditionPathExists={directory}/arm

[Service]
ExecStartPre=/bin/rm -f {directory}/arm
ExecStart={directory}/ktest-agent sample --out={self.node_dir()}/boot-o{o.id} --samplers={','.join(o.samplers)} {quote_all(o.flags)}
RuntimeMaxSec={int(o.max_age)}

[Install]
WantedBy=sysinit.target
"""
        script = f"""set -e
mkdir -p {directory}
chmod 700 {directory}
cp {self.node_dir()}/ktest-agent {directory}/ktest-agent
cat > {unit_file}
touch {directory}/arm
systemctl daemon-reload
systemctl enable --quiet {unit}"""
        res = self.ssh.run(ctx.with_timeout(60), n, script, True, body)
        if res.rc != 0:
            raise RunError(f"rc={res.rc} {res.stderr.strip()}")

    def stop_all_observations(self, ctx: Context) -> None:
        with self._lock:
            observations = list(self.observations)
        for o in observations:
            self.stop_observation(ctx, o)

    def ensure_agent(self, ctx: Context, n: Node) -> str:
        """This run's ktest-agent on the node (copied again after every reboot); its path."""
        path = self.node_dir() + "/ktest-agent"
        res = self.ssh.run(ctx.with_timeout(30), n, f"uname -m; sha256sum {path} 2>/dev/null | cut -d' ' -f1", True)
        lines = res.stdout.strip().split("\n")
        arch = ARCHS.get(lines[0].strip())
        if arch is None:
            raise RunError(f'{n.name}: unsupported architecture "{lines[0]}"')
        binary = agent_binary(arch)
        want = hashlib.sha256(binary).hexdigest()
        if len(lines) > 1 and lines[1].strip() == want:
            return path
        with self._lock:
            need_undo = not self.agent_undo.get(n.name)
            self.agent_undo[n.name] = True
        if need_undo:
            cleanup = f"""systemctl stop 'ktest-agent-{self.id}-*' 2>/dev/null
rm -rf {self.node_dir()}
if mountpoint -q /run/ktest && [ -z "$(ls -A /run/ktest)" ]; then
  umount /run/ktest
fi
true"""
            self.j.push(f"remove ktest-agent from {n.name}", undo.exec_(n.name, cleanup, True))
        # /run is often mounted noexec: the agent runs from a private tmpfs (memory only, gone after a reboot).
        upload = f"""set -e
if ! mountpoint -q /run/ktest; then
  mkdir -p /run/ktest
  mount -t tmpfs -o mode=0700,size=256m tmpfs /run/ktest
fi
d={self.node_dir()}
mkdir -p "$d"
chmod 700 "$d"
cat > "$d/ktest-agent.tmp"
chmod 700 "$d/ktest-agent.tmp"
mv "$d/ktest-agent.tmp" "$d/ktest-agent\""""
        res = self.ssh.run(ctx.with_timeout(300), n, upload, True, binary)
        if res.rc != 0:
            raise RunError(f"copying ktest-agent to {n.name}: rc={res.rc} {res.stderr.strip()}")
        self.log.printf(f"ktest-agent ({arch}, {len(binary) // 1024} KiB) copied to {n.name}")
        return path

    def pull_dir(self, ctx: Context, n: Node, remote: str, local: str) -> None:
        """Copy a node directory here (tar over SSH) and remove it on the node."""
        res = self.ssh.run(ctx.with_timeout(300), n, f"tar -C {quote(remote)} -cf - . && rm -rf {quote(remote)}", True)
        if res.rc != 0:
            raise RunError(f"reading {remote} on {n.name}: rc={res.rc} {res.stderr.strip()}")
        os.makedirs(local, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(res.raw_stdout), mode="r:") as tar:
            for member in tar:
                name = os.path.normpath(member.name)
                if not member.isreg() or not is_local(name):
                    continue
                f = tar.extractfile(member)
                if f is None:
                    continue
                with open(os.path.join(local, name), "wb") as out:
                    out.write(f.read())


def _release(j: Journal, undo_id: int) -> None:
    """Release a segment's undo; a boot segment has none (ID 0), and Go ignores that error."""
    try:
        j.release(undo_id)
    except Exception:
        pass


def quote_all(args: list[str]) -> str:
    return " ".join(quote(a) for a in args)


def agent_binary(arch: str) -> bytes:
    """ktest-agent for a node architecture: in $KTEST_HOME/.cache, or built there with Go."""
    name = "ktest-agent-linux-" + arch
    home = ktest_home()
    if home:
        for candidate in (name, f"ktest-agent-{version().removesuffix('-dev')}-linux-{arch}"):
            try:
                with open(os.path.join(home, ".cache", candidate), "rb") as f:
                    return f.read()
            except OSError:
                pass
    if not home:
        raise RunError(f"no {name} next to the ktest binary (set KTEST_HOME to a checkout to build it)")
    if shutil.which("go") is None:
        raise RunError(f"no {name} in {home}/.cache and no Go toolchain to build it")
    out = os.path.join(home, ".cache", name)
    env = dict(os.environ, CGO_ENABLED="0", GOOS="linux", GOARCH=arch)
    proc = subprocess.run(["go", "build", "-trimpath", "-ldflags", "-s -w", "-o", out, "./cmd/ktest-agent"], cwd=home, env=env,
                          capture_output=True, check=False)
    if proc.returncode != 0:
        raise RunError(f"building {name}: exit status {proc.returncode}: {proc.stdout.decode() + proc.stderr.decode()}")
    with open(out, "rb") as f:
        return f.read()


class RunError(Exception):
    pass


def _write(path: str, text: str) -> None:
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError:
        pass


def _killpg(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except OSError:
        pass


# --- JSON-RPC over a unix socket -----------------------------------------------------------------

class RPCServer:
    """JSON-RPC 2.0, one JSON object per line. Each SDK thread uses its own connection; each
    connection is served by its own thread, so a long call never blocks a short one."""

    def __init__(self, ctx: Context, path: str, methods: dict[str, Handler]) -> None:
        self.ctx = ctx
        self.methods = methods
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(path)
        self.sock.listen(64)
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._accept = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._accept.start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            th = threading.Thread(target=self._handle, args=(conn,), daemon=True)
            with self._lock:
                self._threads.append(th)
            th.start()

    def close(self) -> None:
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()

    def wait(self) -> None:
        self._accept.join()
        with self._lock:
            threads = list(self._threads)
        for th in threads:
            th.join()

    def _handle(self, conn: socket.socket) -> None:
        with conn, conn.makefile("rwb") as f:
            while True:
                try:
                    line = f.readline()
                except OSError:
                    return
                if not line:
                    return
                resp: dict[str, Any] = Struct(jsonrpc="2.0")
                try:
                    req = loads_numbers(line)
                    if not isinstance(req, dict):
                        raise ValueError("json: cannot unmarshal into Go value of type engine.rpcRequest")
                except ValueError as e:
                    resp["id"] = None
                    resp["error"] = Struct(code=-32700, message=f"parse error: {e}")
                else:
                    resp["id"] = req.get("id")
                    result, error = self._call(req)
                    if error is not None:
                        resp["error"] = Struct(code=error.code, message=error.message)
                    else:
                        resp["result"] = result
                try:
                    f.write((dumps(resp) + "\n").encode())
                    f.flush()
                except OSError:
                    return

    def _call(self, req: dict[str, Any]) -> tuple[Any, RPCError | None]:
        return dispatch(self.ctx, self.methods, str(req.get("method") or ""), req.get("params"))


def dispatch(ctx: Context, methods: dict[str, Handler], method: str, params: Any) -> tuple[Any, RPCError | None]:
    """One engine call: its result, or the error to answer with."""
    h = methods.get(method)
    if h is None:
        return None, RPCError(CODE_METHOD, "unknown method " + method)
    if ctx.err() is not None:
        return None, RPCError(CODE_CANCELLED, "the run is being stopped")
    try:
        result = h(ctx, params or {})
    except RPCError as e:
        return None, e
    except Exception as e:
        if ctx.err() is not None:
            return None, RPCError(CODE_CANCELLED, f"the run is being stopped: {e}")
        return None, RPCError(CODE_FAILED, str(e))
    if result is None:
        result = {}
    return result, None


# --- entry points -----------------------------------------------------------------------------

def run_scenario(ctx: Context, env: Env, scenario: str, meta: Meta, params: dict[str, Any], opts: Options) -> tuple[int, str]:
    """A described scenario against a loaded environment: the exit code and run dir."""
    r = Run(env, scenario, meta, params, opts)
    r.check_requires()
    r.create_dir()
    with open(os.path.join(r.dir, "log.txt"), "a", encoding="utf-8") as log_file:
        r.log = Logger(opts.out, log_file)
        r.ansible = Runner(env.site.ansible, r.log.prefixed(""))
        r.journal = Journal(os.path.join(r.dir, "undo.jsonl"))
        r.results = Results(r.dir)
        return r.execute(ctx), r.dir


def run(ctx: Context, opts: Options) -> int:
    scenario = os.path.abspath(opts.scenario)
    meta = describe(ctx, scenario)
    params = resolve_params(meta, opts.sets)
    env = load_env(ctx, opts.site_path, opts.out)
    code, _ = run_scenario(ctx, env, scenario, meta, params, opts)
    return code


def health(ctx: Context, site_path: str, dry_run: bool, out: TextIO) -> int:
    """The built-in health scenario: the site's recipes are checked before it and what is broken is fixed."""
    sdk = sdk_path()
    if not sdk:
        raise ParamError("sdk/python not found (set KTEST_HOME)")
    return run(ctx, Options(site_path=site_path, scenario=os.path.join(sdk, "ktest", "builtin", "health_check.py"), dry_run=dry_run,
                            yes=True, out=out))


__all__ = ["Env", "Meta", "Options", "ParamError", "RunError", "SiteError", "describe", "health", "load_env", "resolve_params", "run",
           "run_scenario"]
