"""One scenario run: run the Python test in this process, answer its SDK calls (the public
methods of Run), and on every exit path run collectors and the undo journal, then write the
verdicts."""

import contextlib
import copy
import datetime
import hashlib
import importlib.metadata
import io
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from typing import Any, TextIO, override

import click

from . import journal as undo
from .. import _engine, runner
from .._api import seconds
from .._engine import Cancelled, GuardRefused, KtestError
from .ansible import AnsibleError, Runner
from .journal import Journal, UndoAction
from .kube import Client as KubeClient
from .kube import KubeError, ListOptions, Ref, count_states, decode, format_counts
from .proc import Context, background, run_command
from .results import EXIT_CODES, Results, health_finding, print_verdicts, timestamp, write_json
from .site import Node, Site, SiteError, load, resolve
from .ssh import Client as SSHClient
from .ssh import quote
from .summary import summarize

SAMPLERS = ["cni_exec", "kube_proxy", "pressure", "xtables_lock"]
ARCHS = {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


def guard_error(message: str) -> GuardRefused:
    return GuardRefused(message)


def params_error(message: str) -> KtestError:
    return KtestError(message)


# Set when a run was stopped by a signal, so a sweep stops instead of going on.
interrupted = threading.Event()


def ktest_home() -> str:
    """The ktest checkout this engine is in (empty if it was installed some other way)."""
    here = os.path.dirname(os.path.dirname(sdk_path()))
    return here if os.path.exists(os.path.join(here, "pyproject.toml")) else ""


def bundle_path() -> str:
    """The files that `make wheel` adds to an installed package: the agents and cmd/."""
    return os.path.join(sdk_path(), "ktest", "_bundle")


def version() -> str:
    """The version of the ktest package (in run.json). A checkout has it too: uv sync installs it."""
    try:
        return importlib.metadata.version("ktest")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def stamp() -> str:
    """Now as a run dir name part: 20261207T100000Z."""
    return datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")


def is_local(path: str) -> bool:
    """A relative path that stays inside its directory."""
    if path == "" or os.path.isabs(path) or "\x00" in path:
        return False
    clean = os.path.normpath(path)
    return clean != ".." and not clean.startswith("../")


def truncate(s: str, n: int) -> str:
    return s if len(s) <= n else s[:n] + "..."


# --- params -------------------------------------------------------------------------------------


@dataclass
class Meta:
    """What a scenario declares, as printed by `python -m ktest.runner describe`."""
    name: str
    doc: str = ""
    params: dict[str, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> "Meta":
        return cls(str(raw.get("name") or ""), str(raw.get("doc") or ""), dict(raw.get("params") or {}))

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name}
        if self.doc:
            out["doc"] = self.doc
        if self.params:
            specs: dict[str, Any] = {}
            for k, p in self.params.items():
                spec: dict[str, Any] = {"type": str(p.get("type") or "")}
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
BOOLS = {"true": True, "yes": True, "on": True, "1": True, "false": False, "no": False, "off": False, "0": False}


def convert(typ: str, raw: str) -> Any:
    """A --set value as the param's declared type (a duration stays a string)."""
    try:
        if typ == "int":
            return int(raw)
        if typ == "float":
            return float(raw)
        if typ == "duration":
            seconds(raw)
    except ValueError:
        raise ParamError(
            f"not {'a duration' if typ == 'duration' else 'an int' if typ == 'int' else 'a float'}: {raw!r}") from None
    if typ == "bool":
        if raw.lower() not in BOOLS:
            raise ParamError(f"not true or false: {raw!r}")
        return BOOLS[raw.lower()]
    return raw


def resolve_params(meta: Meta, sets: list[str]) -> dict[str, Any]:
    """Fill declared defaults and convert --set key=value strings to the declared types."""
    given: dict[str, str] = {}
    for s in sets:
        key, sep, value = s.partition("=")
        if not sep:
            raise ParamError(f'--set "{s}": want key=value')
        if key not in meta.params:
            raise ParamError(
                f"--set {key}: scenario {meta.name} has no such param (has: {', '.join(sorted(meta.params))})")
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
        if choices and value not in choices:
            raise ParamError(f"param {name}: {value!r} is not one of {choices}")
        out[name] = value
    return out


# --- paths ------------------------------------------------------------------------------------


def sdk_path() -> str:
    """The directory the ktest package is in (sdk/python in a checkout): scenarios import it from there."""
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def describe(scenario: str) -> Meta:
    """The name, doc and params that the scenario declares."""
    try:
        return Meta.from_json(runner.load(scenario).describe())
    except runner.LoadError as e:
        raise ParamError(str(e)) from None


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
                out.write(paint(text) if _is_terminal(out) else text)
                out.flush()

    def prefixed(self, prefix: str) -> Callable[[str], None]:
        return lambda line: self.line(prefix + line)


# Colors for the terminal: (pattern, color, bold). Each pattern colors its first match in a line.
_TIME = re.compile(r"^\d\d:\d\d:\d\d ")
_COLORS = [
    (re.compile(r"^== .*"), "", True),  # a step
    (re.compile(r"^check pass\b|^  ok\b"), "green", False),
    (re.compile(r"^check warn\b|^  warn\b"), "yellow", False),
    (re.compile(r"^check fail\b|^  FAIL\b|^  ERROR\b|FAILED|NOT FIXED|^  [A-Z ]{8,}:"), "red", True),
    (re.compile(r"^passed\b"), "green", True),  # the status of the run
    (re.compile(r"^incomplete\b"), "yellow", True),
    (re.compile(r"^(failed|error)\b"), "red", True),
]


def paint(text: str) -> str:
    """Color the lines of text for a terminal. The time at the start of a line is grey."""
    lines = []
    for line in text.split("\n"):
        time_part = _TIME.match(line)
        body = line[time_part.end():] if time_part else line
        for pattern, color, bold in _COLORS:
            body = pattern.sub(lambda m, c=color, b=bold: click.style(m.group(0), fg=c or None, bold=b), body, count=1)
        lines.append((click.style(time_part.group(0), fg="bright_black") if time_part else "") + body)
    return "\n".join(lines)


def _is_terminal(out: TextIO) -> bool:
    """Colors only for a terminal, and not if NO_COLOR is set (no-color.org)."""
    return not os.environ.get("NO_COLOR") and hasattr(out, "isatty") and out.isatty()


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
    nodes, warnings = [], []
    try:
        nodes, warnings = resolve(s, discovered)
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
    max_age: float
    active: dict[str, Segment] = field(default_factory=dict)
    results: dict[str, list[dict[str, Any]]] = field(default_factory=dict)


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
    yes: bool = False
    out: TextIO = sys.stdout


def duration_or(v: Any, fallback: float) -> float:
    """A duration param (a number of seconds or "90s", "5m", "1h30m") in seconds, or the fallback
    when it was not given."""
    if v is None:
        return fallback
    try:
        if isinstance(v, bool) or not isinstance(v, (str, int, float)):
            raise ValueError
        return seconds(v)
    except ValueError:
        raise params_error(f"not a duration: {v!r}") from None


class Run:

    def __init__(self, env: Env, scenario: str, meta: Meta, params: dict[str, Any], opts: Options) -> None:
        self.scenario = scenario
        self.site = env.site
        self.nodes = env.nodes
        self.kube = env.kube
        self.ssh = env.ssh
        self.meta = meta
        self.params = params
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
        self.pending_reboots: dict[str, PendingReboot] = {}
        self.ctx = background()  # the context of the SDK calls (connect)
        self.confirmed: dict[str, bool] = {}
        self.collectors: list[Collector] = []
        self.observations: list[Observation] = []
        self.agent_undo: dict[str, bool] = {}
        self.collected = False
        self.cwd = os.path.dirname(self.site.path)  # where local commands (t.shell) run
        self._inventory_once = threading.Lock()
        self._inventory: tuple[dict[str, Any] | None, Exception | None] | None = None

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
            raise KtestError("no cluster connection")
        return self.kube

    def create_dir(self, directory: str = "") -> None:
        """runs/<id>, and runs/latest pointing to it; or `directory` (a session's state dir)."""
        suffix = secrets.token_hex(2)
        now = stamp()
        self.label = f"{now}-{suffix}"
        self.id = f"{now}-{self.meta.name}-{suffix}"
        if directory:
            self.dir = directory
        else:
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
        write_json(
            os.path.join(self.dir, "run.json"), {
                "id": self.id,
                "label": self.label,
                "scenario": self.scenario,
                "meta": self.meta.to_json(),
                "site": self.site.path,
                "cluster": self.kube.host if self.kube is not None else "",
                "nodes": [n.to_json() for n in self.nodes],
                "version": version(),
                "started": timestamp(fraction=False),
            })

    def node(self, name: str) -> Node:
        for n in self.nodes:
            if n.name == name:
                return n
        raise params_error(f'unknown node "{name}"')

    # --- execute ---

    def execute(self, parent: Context) -> int:
        """Run the scenario in this process, then the collectors and undo, and write the verdicts."""
        started = timestamp(fraction=False)
        self.log.printf(f"run {self.id}: scenario {self.meta.name} params {json.dumps(self.params)}")
        scenario_ctx = parent.child()
        cleanup_ctx = background()
        phase, signals = "scenario", 0

        def on_signal(signum: int, frame: Any) -> None:
            nonlocal phase, signals
            signals += 1
            interrupted.set()  # a sweep stops after this run
            if phase == "scenario":
                phase = "stopping"
                self.log.printf("interrupted: the scenario stops, then collectors and undo run"
                                " (send the signal again to stop the cleanup)")
                scenario_ctx.cancel()
                raise Cancelled("interrupted")  # in the scenario code, at the point where it is now
            if signals > 1:
                self.log.printf("second signal: the cleanup stops")
                cleanup_ctx.cancel()

        previous = {s: signal.signal(s, on_signal) for s in (signal.SIGINT, signal.SIGTERM)}
        control = tempfile.mkdtemp(prefix="ktest-")
        try:
            self.ssh.multiplex(control)
            self.ssh.warm(self.nodes)
            self.r.event("engine", "scenario.start", "", {"params": self.params})
            output = _LineWriter(self.log.prefixed("scenario| "))
            try:
                with self.connect(scenario_ctx), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                    runner.run(runner.load(self.scenario))
            except Cancelled:
                pass  # the signal came between two steps of the runner
            except runner.LoadError as e:
                self.r.error(str(e))
            finally:
                output.flush()
            if phase == "stopping":
                self.r.error("interrupted: the scenario was stopped before it finished")
            phase = "cleanup"
            self.r.event("engine", "scenario.end", "", None)
            scenario_ctx.cancel()  # background threads of the scenario stop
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
            shutil.rmtree(control, ignore_errors=True)
            for s, h in previous.items():
                signal.signal(s, h)

    @contextlib.contextmanager
    def connect(self, ctx: Context) -> Generator[None]:
        """Make this run the engine of the SDK calls in this process, while the block runs. The SDK
        calls use ctx: when ctx ends, the calls raise Cancelled."""
        self.ctx = ctx
        _engine.attach(self)
        try:
            yield
        finally:
            _engine.attach(None)

    def collect(self, ctx: Context) -> None:
        """The registered and default collectors; failures are logged, never fatal."""
        self.log.printf("collecting")
        directory = os.path.join(self.dir, "collect")
        cluster = os.path.join(directory, "cluster")
        os.makedirs(cluster, exist_ok=True)
        if self.kube is not None:
            for name, opts in (("nodes.json", ListOptions("v1", "Node")),
                               ("pods.json", ListOptions("v1", "Pod",
                                                         all_namespaces=True)), ("events.json",
                                                                                 ListOptions("v1",
                                                                                             "Event",
                                                                                             all_namespaces=True))):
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
                    except KtestError as e:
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

    # --- the methods that the SDK calls ---

    def info(self) -> dict[str, Any]:
        # Copies: a test that changes them must not change the run.
        return copy.deepcopy({
            "run_id": self.id,
            "run_label": self.label,
            "vars": self.site.vars,
            "health": self.site.health,
            "run_dir": self.dir,
            "scenario": self.meta.name,
            "params": self.params
        })

    def error(self, message: str) -> None:
        self.r.error(message)

    def log_line(self, message: str) -> None:
        self.log.printf(message)

    def event(self, name: str, node: str | None = None, attrs: dict[str, Any] | None = None) -> None:
        self.r.event("scenario", name, (node or ""), attrs)

    def check(self,
              name: str,
              ok: bool,
              severity: str = "fail",
              node: str | None = None,
              evidence: Any = None) -> dict[str, Any]:
        severity = severity or "fail"
        if severity not in ("fail", "warn"):
            raise params_error("severity must be fail or warn")
        verdict = self.r.check(name, ok, severity, (node or ""), evidence)
        self.log.printf(f"check {verdict}: {name}")
        return {"verdict": verdict}

    def write_artifact(self, name: str, content: str) -> dict[str, Any]:
        if not is_local(name):
            raise params_error("artifact name must be a relative path inside the run dir")
        path = os.path.join(self.dir, "artifacts", os.path.normpath(name))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
        except OSError as e:
            raise KtestError(f"writing {path}: {e.strerror or e}") from None
        return {"path": path}

    def register_collector(self, node: str, name: str, cmd: str, sudo: bool = True) -> None:
        self.node(node)
        if not is_local(name):
            raise params_error("collector name must be a relative path")
        with self._lock:
            self.collectors.append(Collector(name, node, cmd, sudo))

    def node_list(self) -> list[dict[str, Any]]:
        return [n.to_json() for n in self.nodes]

    def inventory(self) -> Any:
        """Node groups and vars from the site's Ansible inventory, read on first use."""
        ctx = self.ctx
        with self._inventory_once:
            if self._inventory is None:
                try:
                    self._inventory = (self.ansible.inventory(ctx), None)
                except AnsibleError as e:
                    self._inventory = (None, e)
        value, err = self._inventory
        if err is not None:
            raise err
        return copy.deepcopy(value)  # a test that changes it must not change the next answer

    def exec(self,
             node: str,
             cmd: str,
             sudo: bool = True,
             timeout: Any = None,
             stdin: str | None = None,
             undo_cmd: str | None = None) -> dict[str, Any]:
        """Run cmd on the node. With undo_cmd, the undo is in the journal before cmd runs."""
        n = self.node(node)
        undo_id = 0
        if undo_cmd:
            undo_id = self.j.push(f"exec on {n.name}: {truncate(undo_cmd, 200)}", undo.exec_(n.name, undo_cmd, sudo))
        res = self.ssh.run(self.ctx.with_timeout(duration_or(timeout, 60)), n, cmd, sudo, stdin or "")
        return {"rc": res.rc, "stdout": res.stdout, "stderr": res.stderr, "duration": res.duration, "undo_id": undo_id}

    def boot_id(self, node: str) -> dict[str, Any]:
        ctx = self.ctx
        n = self.node(node)
        return {"boot_id": self.ssh.boot_id(ctx.with_timeout(30), n)}

    def confirm(self, capability: str, node: str) -> None:
        """Ask on the terminal before a reboot (confirm_reboot), unless --yes."""
        if self.yes or not self.site.confirm_reboot:
            return
        key = f"{capability}/{node}"
        with self._lock:
            if self.confirmed.get(key):
                return
        try:
            tty = open("/dev/tty", "r+", encoding="utf-8")  # noqa: SIM115
        except OSError:
            raise guard_error(
                f"{capability} on {node} needs confirmation and there is no terminal: pass --yes") from None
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
        """Mark a node disrupted until a wait.node_ready on it succeeds; one node at a time."""
        with self._lock:
            others = [name for name in self.disrupted if name != n.name]
            if others:
                raise guard_error(
                    f"{capability} on {n.name} refused: {others[0]} is still disrupted (wait.node_ready on it first)")
            self.disrupted[n.name] = True

    def reboot_begin(self, node: str, via: str, timeout: Any = None) -> dict[str, Any]:
        """Step 1 of node.reboot(): check the guards, read the boot ID, prepare the observations.
        Step 2, the start of the reboot, is the reboot method in the test."""
        n = self.node(node)
        seconds_left = duration_or(timeout, 15 * 60)
        self.confirm("node.reboot", n.name)
        self.disrupt(n, "node.reboot")
        try:
            old = self.ssh.boot_id(self.ctx.with_timeout(30), n)
        except Exception as e:
            raise RunError(f"reading boot ID before the reboot: {e}") from None
        pending = PendingReboot(via, old, time.time(), time.monotonic() + seconds_left, seconds_left, [])
        self.log.printf(f"rebooting {n.name} via {via} (boot_id {old})")
        self.r.event("engine", "reboot.requested", n.name, {"backend": via, "boot_id": old})
        pending.paused = self.before_reboot(self.ctx, n)
        with self._lock:
            self.pending_reboots[n.name] = pending
        return {"old_boot_id": old}

    def reboot_end(self, node: str, error: str = "") -> dict[str, Any]:
        """Step 3: wait for a new boot ID. If the reboot method failed (error), the reboot did not
        start: observations continue in this boot."""
        ctx = self.ctx
        n = self.node(node)
        with self._lock:
            pending = self.pending_reboots.pop(n.name, None)
        if pending is None:
            raise params_error(f"no reboot of {n.name} was started")
        if error:
            self.abandon_reboot(ctx, n, pending, error)
            raise RunError(f"reboot of {n.name} via {pending.via}: {error}")
        return self.await_reboot(ctx, n, pending)

    def abandon_reboot(self, ctx: Context, n: Node, pending: PendingReboot, reason: str) -> None:
        """A reboot that was never issued: observations continue in this boot."""
        self.r.event("engine", "reboot.failed", n.name, {"backend": pending.via, "error": truncate(reason, 300)})
        self.after_reboot(ctx, n, pending.paused)

    def await_reboot(self, ctx: Context, n: Node, pending: PendingReboot) -> Any:
        """Succeeds only when the node answers with a different boot ID."""
        issued = timestamp()
        self.r.event("engine", "reboot.issued", n.name, None)
        down: str | None = None
        first = True
        while True:
            if time.monotonic() > pending.deadline:
                raise RunError(f"reboot of {n.name}: boot ID still {pending.old} after {pending.timeout:g}s"
                               f" (down seen: {'yes' if down else 'no'})")
            # Check before the sleep: some reboot methods return only when the node is back.
            if not first:
                e = ctx.sleep(3)
                if e is not None:
                    raise RunError(str(e))
            first = False
            try:
                bid = self.ssh.boot_id(ctx.with_timeout(15), n)
            except Exception:
                if down is None:
                    down = timestamp()
                    self.r.event("engine", "node.unreachable", n.name, None)
                    self.log.printf(f"{n.name} is down")
                continue
            if bid != pending.old:
                up = timestamp()
                self.r.event("engine", "node.booted", n.name, {"boot_id": bid})
                self.log.printf(f"{n.name} is back with boot_id {bid},"
                                f" {time.time() - pending.requested:.0f}s after the reboot was requested")
                self.after_reboot(ctx, n, pending.paused)
                return {
                    "node": n.name,
                    "old_boot_id": pending.old,
                    "new_boot_id": bid,
                    "issued_at": issued,
                    "down_at": down,
                    "up_at": up
                }

    # --- cluster ---

    def k8s_apply(self, manifest: str, with_undo: bool = True) -> dict[str, Any]:
        ctx = self.ctx
        try:
            objs = decode(manifest)
        except KubeError as e:
            raise params_error(str(e)) from None
        refs: list[dict[str, Any]] = []
        undo_ids: list[int] = []
        for obj in objs:
            ref = self.k.ref_of(ctx, obj)
            if with_undo:
                owner, exists = self.k.owner(ctx, ref)
                if exists and owner != self.label:
                    raise guard_error(f"{ref} already exists and was not created by this run; undo would delete it."
                                      " Pass undo=False to change it without undo")
            self.r.event("engine", "k8s.apply", "", {"ref": str(ref)})
            if with_undo:
                undo_ids.append(self.j.push(f"delete {ref}", undo.k8s_delete(ref.to_json())))
            self.k.apply(ctx, obj, self.label if with_undo else "")
            refs.append(ref.to_json())
        return {"refs": refs, "undo_ids": undo_ids}

    def k8s_get(self, api_version: str, kind: str, name: str, namespace: str | None = None) -> dict[str, Any]:
        ctx = self.ctx
        return {"object": self.k.get(ctx, Ref(api_version, kind, name, namespace or ""))}

    def k8s_list(self,
                 api_version: str,
                 kind: str,
                 namespace: str | None = None,
                 all_namespaces: bool = False,
                 label_selector: str | None = None,
                 field_selector: str | None = None) -> dict[str, Any]:
        ctx = self.ctx
        return {
            "items":
            self.k.list(
                ctx,
                ListOptions(api_version, kind, namespace or "", all_namespaces, label_selector or "", field_selector
                            or ""))
        }

    def k8s_patch(self,
                  api_version: str,
                  kind: str,
                  name: str,
                  patch: Any,
                  namespace: str | None = None,
                  type: str = "merge",
                  undo_patch: Any = None) -> dict[str, Any]:
        ctx = self.ctx
        ref = Ref(api_version, kind, name, namespace or "")
        self.r.event("engine", "k8s.patch", "", {"ref": str(ref), "patch": patch})
        undo_id = 0
        if undo_patch is not None:
            undo_id = self.j.push(f"patch {ref} back", undo.k8s_patch(ref.to_json(), type, undo_patch))
        self.k.patch(ctx, ref, type, patch)
        return {"undo_id": undo_id}

    def k8s_delete(self, api_version: str, kind: str, name: str, namespace: str | None = None, wait: Any = 0) -> None:
        ctx = self.ctx
        ref = Ref(api_version, kind, name, namespace or "")
        self.r.event("engine", "k8s.delete", "", {"ref": str(ref)})
        self.k.delete(ctx, ref, duration_or(wait, 0))

    def play(self,
             play: str,
             limit: str | None = None,
             vars: dict[str, Any] | None = None,
             undo_play: str | None = None,
             undo_limit: str | None = None,
             undo_vars: dict[str, Any] | None = None,
             env: dict[str, str] | None = None) -> dict[str, Any]:
        ctx = self.ctx
        self.ansible.available()
        path = self.ansible.resolve(play)
        if not os.path.exists(path):
            raise params_error(f"play {play}: {path} does not exist")
        self.r.event("engine", "ansible.play", limit or "", {"play": play, "vars": vars})
        undo_id = 0
        if undo_play or undo_vars is not None:
            back = undo_play or play
            back_limit = undo_limit or limit or ""
            undo_id = self.j.push(f"play {back} limit={back_limit} vars={json.dumps(undo_vars)}",
                                  undo.ansible(back, back_limit, undo_vars, env))
        self.ansible.play(ctx, play, limit or "", vars, env)
        return {"undo_id": undo_id}

    def undo_run(self, undo_id: int) -> None:
        ctx = self.ctx
        self.j.run_one(ctx, undo_id, self.undo)

    def undo(self, ctx: Context, a: UndoAction) -> None:
        """Perform one journalled undo action."""
        if a.get("k8s_delete"):
            self.k.delete(ctx, Ref.from_json(a["k8s_delete"]), 300)
        elif a.get("k8s_patch"):
            body = a["k8s_patch"]
            self.k.patch(ctx, Ref.from_json(body.get("ref") or {}), str(body.get("type") or ""), body.get("patch"))
        elif a.get("ansible"):
            body = a["ansible"]
            self.ansible.play(ctx, str(body.get("play") or ""), str(body.get("limit") or ""), body.get("vars"),
                              body.get("env"))
        elif a.get("exec"):
            body = a["exec"]
            n = self.node(str(body.get("node") or ""))
            res = self.ssh.run(ctx.with_timeout(300), n, str(body.get("cmd") or ""), bool(body.get("sudo")))
            if res.rc != 0:
                raise RunError(f"rc={res.rc} {truncate(res.stderr, 500)}")
        else:
            raise RunError("empty undo action")

    # --- waits ---

    def wait_node_ready(self, node: str, boot_id: str | None = None, timeout: Any = None) -> dict[str, Any]:
        ctx = self.ctx
        n = self.node(node)
        timeout = duration_or(timeout, 600)
        start = time.monotonic()
        last: Any = None
        while True:
            try:
                st = self.k.node_status(ctx, n.name)
            except KubeError as e:
                last = str(e)
            else:
                last = st.to_json()
                if st.ready and (not boot_id or st.boot_id == boot_id):
                    with self._lock:
                        self.disrupted.pop(n.name, None)
                    self.r.event("engine", "node.ready", n.name, {"boot_id": st.boot_id})
                    return {"ok": True, "elapsed": time.monotonic() - start, "state": last}
            if time.monotonic() - start > timeout:
                return {"ok": False, "elapsed": time.monotonic() - start, "state": last}
            e = ctx.sleep(2)
            if e is not None:
                raise RunError(str(e))

    def wait_pods_settled(self,
                          node: str,
                          namespace: str | None = None,
                          timeout: Any = None,
                          interval: Any = None) -> dict[str, Any]:
        ctx = self.ctx
        n = self.node(node)
        timeout = duration_or(timeout, 600)
        interval = duration_or(interval, 5)
        start = time.monotonic()
        while True:
            state: dict[str, Any] = {}
            settled = False
            try:
                states = self.k.pods_on_node(ctx, n.name, (namespace or ""))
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

    def metric(self, name: str, value: float, unit: str | None = None, node: str | None = None) -> None:
        if not name:
            raise params_error("metric needs a name")
        self.r.metric(name, value, (unit or ""), (node or ""))

    # --- local commands ---

    def local_exec(self,
                   cmd: str,
                   timeout: Any = None,
                   env: dict[str, str] | None = None,
                   stream: bool = False) -> dict[str, Any]:
        """sh -c cmd on this machine, in the site file's directory. With stream, each output line
        also goes to the run log."""
        ctx = self.ctx
        timeout = duration_or(timeout, 60)
        self.r.event("engine", "local.exec", "", {"cmd": truncate(cmd, 300)})
        environ = dict(os.environ)
        environ.update(env or {})
        on_line = self.log.prefixed("local| ") if stream else None
        done = run_command(ctx.with_timeout(timeout), ["sh", "-c", cmd], cwd=self.cwd, env=environ, on_line=on_line)
        return {
            "rc": done.rc if done.rc >= 0 else -1,
            "stdout": done.stdout.decode(errors="replace"),
            "stderr": done.stderr.decode(errors="replace"),
            "duration": done.duration
        }

    def health_report(self, phase: str, findings: list[dict[str, Any]]) -> None:
        self.r.health([health_finding(f, phase) for f in findings or []])

    def collect_run(self) -> None:
        """Run the collectors now (before recovery changes the state they should capture)."""
        ctx = self.ctx
        with self._lock:
            already = self.collected
            self.collected = True
        if not already:
            self.collect(ctx)

    def run_status(self) -> dict[str, Any]:
        failed, errors = self.r.counts()
        return {"failed_checks": failed, "errors": errors}

    # --- observations ---

    def observe_start(self, nodes: list[str], samplers: list[str], max_duration: Any = None) -> dict[str, Any]:
        ctx = self.ctx
        samplers = list(samplers or [])
        nodes = list(nodes or [])
        for s in samplers:
            if s not in SAMPLERS:
                raise params_error(f'unknown sampler "{s}" (known: {", ".join(SAMPLERS)})')
        if not samplers or not nodes:
            raise params_error("observe needs nodes and samplers")
        max_age = duration_or(max_duration, 6 * 3600)
        with self._lock:
            obs = Observation(len(self.observations) + 1, nodes, samplers, max_age)
            self.observations.append(obs)
        for name in nodes:
            n = self.node(name)
            try:
                self.start_segment(ctx, obs, n)
            except Exception as e:
                raise RunError(f"observe on {name}: {e}") from None
        self.r.event("engine", "observe.start", "", {"id": obs.id, "samplers": samplers, "nodes": nodes})
        return {"id": obs.id}

    def observe_stop(self, observation_id: int) -> dict[str, Any]:
        ctx = self.ctx
        with self._lock:
            obs = self.observations[observation_id - 1] if 1 <= observation_id <= len(self.observations) else None
        if obs is None:
            raise params_error(f"no observation {observation_id}")
        self.stop_observation(ctx, obs)
        self.r.event("engine", "observe.stop", "", {"id": obs.id})
        return {"nodes": copy.deepcopy(obs.results)}

    def stop_observation(self, ctx: Context, obs: Observation) -> None:
        for name in obs.nodes:
            if name not in obs.active:
                continue
            try:
                n = self.node(name)
            except KtestError:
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
        undo_id = self.j.push(f"stop {unit} on {n.name}",
                              undo.exec_(n.name, f"systemctl stop {unit} 2>/dev/null; true", True))
        cmd = (f"systemd-run --quiet --collect --unit={unit} --property=RuntimeMaxSec={int(obs.max_age)} {path} sample "
               f"--out={directory} --samplers={','.join(obs.samplers)}")
        res = self.ssh.run(ctx.with_timeout(30), n, cmd, True)
        if res.rc != 0:
            raise RunError(f"starting {unit}: rc={res.rc} {res.stderr.strip()}")
        obs.active[n.name] = Segment(seq, unit, directory, undo_id)

    def stop_segment(self, ctx: Context, obs: Observation, n: Node) -> None:
        """Stop a node's samplers, pull and summarize their data."""
        s = obs.active.pop(n.name)
        local = os.path.join("series", n.name, f"o{obs.id}-s{s.seq}")
        result: dict[str, Any] = {
            "seq": s.seq,
            "boot_id": "",
            "from_boot": s.boot,
            "started": 0.0,
            "stopped": 0.0,
            "path": local,
            "summaries": {}
        }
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

    def summarize(self, result: dict[str, Any], errors: dict[str, str], directory: str, samplers: list[str]) -> None:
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
                self.log.printf(f"observe {o.id}: arming the boot sampler on {n.name} failed ({e});"
                                " observing resumes once SSH is back")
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
        cleanup = (f"systemctl disable --now {unit} 2>/dev/null; rm -f {unit_file}; rm -rf {directory};"
                   " systemctl daemon-reload; true")
        self.j.push(f"remove boot sampler {unit} from {n.name}", undo.exec_(n.name, cleanup, True))
        body = f"""[Unit]
Description=ktest boot sampler for run {self.id} (one boot only)
DefaultDependencies=no
After=local-fs.target
Before=containerd.service kubelet.service
ConditionPathExists={directory}/arm

[Service]
ExecStartPre=/bin/rm -f {directory}/arm
ExecStart={directory}/ktest-agent sample --out={self.node_dir()}/boot-o{o.id} --samplers={','.join(o.samplers)}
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
    """Release a segment's undo; a boot segment has none (ID 0)."""
    try:
        j.release(undo_id)
    except Exception:
        pass


def agent_binary(arch: str) -> bytes:
    """ktest-agent for a node architecture. In a checkout, it is in .cache: with Go installed, ktest
    builds it there if it is missing or older than its sources. In an installed package, it is in
    the bundle."""
    name = "ktest-agent-linux-" + arch
    home = ktest_home()
    if not home:
        try:
            with open(os.path.join(bundle_path(), name), "rb") as f:
                return f.read()
        except OSError:
            raise RunError(f"no {name} in the package: install a release wheel (make wheel)") from None
    out = os.path.join(home, ".cache", name)
    if shutil.which("go") is None or not _agent_stale(home, out):
        try:
            with open(out, "rb") as f:
                return f.read()
        except OSError:
            raise RunError(f"no {name} in {home}/.cache and no Go toolchain to build it") from None
    env = dict(os.environ, CGO_ENABLED="0", GOOS="linux", GOARCH=arch)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    tmp = f"{out}.{os.getpid()}.{threading.get_ident()}.tmp"  # nodes may build at once
    proc = subprocess.run(["go", "build", "-trimpath", "-buildvcs=false", "-ldflags", "-s -w", "-o", tmp, "./agent"],
                          cwd=home,
                          env=env,
                          capture_output=True,
                          check=False)
    if proc.returncode != 0:
        raise RunError(f"building {name}: exit status {proc.returncode}: {proc.stdout.decode() + proc.stderr.decode()}")
    os.replace(tmp, out)  # never a half-written binary in .cache
    with open(out, "rb") as f:
        return f.read()


def _agent_stale(home: str, binary: str) -> bool:
    """The binary is missing or a Go source of the agent is newer."""
    try:
        built = os.path.getmtime(binary)
    except OSError:
        return True
    sources = [os.path.join(home, "go.mod")]
    for d, _, files in os.walk(os.path.join(home, "agent")):
        sources += [os.path.join(d, f) for f in files]
    return any(os.path.getmtime(p) > built for p in sources if os.path.exists(p))


class RunError(Exception):
    pass


def _write(path: str, text: str) -> None:
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError:
        pass


class _LineWriter(io.TextIOBase):
    """A text stream that sends each complete line to a function (the scenario's print output)."""

    def __init__(self, out: Callable[[str], None]) -> None:
        super().__init__()
        self._out = out
        self._partial = ""
        self._lock = threading.Lock()

    @override
    def write(self, s: str) -> int:
        with self._lock:
            *lines, self._partial = (self._partial + s).split("\n")
        for line in lines:
            self._out(line)
        return len(s)

    @override
    def flush(self) -> None:
        with self._lock:
            rest, self._partial = self._partial, ""
        if rest:
            self._out(rest)


# --- entry points -----------------------------------------------------------------------------


def run_scenario(ctx: Context, env: Env, scenario: str, meta: Meta, params: dict[str, Any],
                 opts: Options) -> tuple[int, str]:
    """A described scenario against a loaded environment: the exit code and run dir."""
    r = Run(env, scenario, meta, params, opts)
    r.create_dir()
    with open(os.path.join(r.dir, "log.txt"), "a", encoding="utf-8") as log_file:
        r.log = Logger(opts.out, log_file)
        r.ansible = Runner(env.site.ansible, r.log.prefixed(""))
        r.journal = Journal(os.path.join(r.dir, "undo.jsonl"))
        r.results = Results(r.dir)
        return r.execute(ctx), r.dir


def run(ctx: Context, opts: Options) -> int:
    scenario = os.path.abspath(opts.scenario)
    meta = describe(scenario)
    params = resolve_params(meta, opts.sets)
    env = load_env(ctx, opts.site_path, opts.out)
    code, _ = run_scenario(ctx, env, scenario, meta, params, opts)
    return code


def health(ctx: Context, site_path: str, out: TextIO) -> int:
    """The built-in health scenario: the site's recipes are checked before it and what is broken is fixed."""
    return run(
        ctx,
        Options(site_path=site_path,
                scenario=os.path.join(sdk_path(), "ktest", "builtin", "health_check.py"),
                yes=True,
                out=out))


__all__ = [
    "Env", "Meta", "Options", "ParamError", "RunError", "SiteError", "describe", "health", "load_env", "resolve_params",
    "run", "run_scenario"
]
