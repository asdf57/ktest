"""One scenario run: run the Python test in this process, answer its SDK calls (the public
methods of Run), and on every exit path run collectors and the undo journal, then write the
verdicts."""

import contextlib
import copy
import datetime
import importlib.metadata
import io
import json
import os
import re
import secrets
import shutil
import signal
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
from .._scenario import Scenario, _Missing
from .._api import PROGRESS_EVERY, Boot, Handle, Result, WaitResult, progress_line, seconds
from .._engine import Cancelled, GuardRefused, KtestError
from .ansible import AnsibleError, Runner
from .journal import Journal, UndoAction
from .kube import Client as KubeClient
from .kube import KubeError, ListOptions, Ref, count_states, decode, format_counts
from .proc import Context, background, run_command
from .results import EXIT_CODES, Results, print_verdicts, timestamp, write_json
from .._paths import sdk_path
from .site import Node, Site, load, resolve
from .ssh import Client as SSHClient
from .ssh import quote

UNDO_DELETE_WAIT = 1800.0  # seconds: an undo waits this long until a deleted object is gone

# Set when a run was stopped by a signal, so a sweep stops instead of going on.
interrupted = threading.Event()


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


class ParamError(Exception):
    pass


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


def resolve_params(scenario: Scenario, sets: list[str]) -> dict[str, Any]:
    """Fill in the defaults, and convert the --set key=value strings to the types of the params."""
    given: dict[str, str] = {}
    for s in sets:
        key, sep, value = s.partition("=")
        if not sep:
            raise ParamError(f'--set "{s}": want key=value')
        if key not in scenario.params:
            raise ParamError(
                f"--set {key}: scenario {scenario.name} has no such param (has: {', '.join(sorted(scenario.params))})")
        given[key] = value
    out: dict[str, Any] = {}
    for name, spec in scenario.params.items():
        if name in given:
            try:
                value = convert(spec.type, given[name])
            except ParamError as e:
                raise ParamError(f"param {name}: {e}") from None
        elif not isinstance(spec.default, _Missing):
            value = spec.default
        else:
            raise ParamError(f"param {name} is required (--set {name}=...)")
        if spec.choices and value not in spec.choices:
            raise ParamError(f"param {name}: {value!r} is not one of {spec.choices}")
        out[name] = value
    return out


# --- paths ------------------------------------------------------------------------------------


def describe(path: str) -> Scenario:
    """The scenario in a file: its name, doc and params."""
    try:
        return runner.load(path)
    except runner.LoadError as e:
        raise ParamError(str(e)) from None


# --- logging -----------------------------------------------------------------------------------


class Logger:
    """Timestamped lines to the terminal and log.txt."""

    def __init__(self, *outs: TextIO) -> None:
        self._outs = outs
        self._lock = threading.Lock()

    def line(self, s: str) -> None:
        text = f"{time.strftime('%H:%M:%S')} {s.rstrip(chr(10))}\n"
        self.write(text)

    def write(self, text: str) -> None:
        with self._lock:
            for out in self._outs:
                out.write(paint(text) if is_terminal(out) else text)
                out.flush()

    def prefixed(self, prefix: str) -> Callable[[str], None]:
        return lambda line: self.line(prefix + line)


# Colors for the terminal: (pattern, color, bold). Each pattern colors its first match in a line.
_TIME = re.compile(r"^\d\d:\d\d:\d\d ")
_COLORS = [
    (re.compile(r"^\[.*\]$"), "", True),  # a step
    (re.compile(r"^check pass\b|^  ok\b"), "green", False),
    (re.compile(r"^check warn\b|^  warn\b"), "yellow", False),
    (re.compile(r"^check fail\b|^  FAIL\b|^  ERROR\b|FAILED|NOT FIXED|^  [A-Z ]{8,}:"), "red", True),
    (re.compile(r"^━━ .*|^summary:"), "", True),  # a run in a sweep, and the summary
    (re.compile(r"^(  )?passed\b"), "green", True),  # the status of a run
    (re.compile(r"^(  )?(incomplete|not run)\b"), "yellow", True),
    (re.compile(r"^(  )?(failed|error)\b"), "red", True),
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


def is_terminal(out: TextIO) -> bool:
    """Colors only for a terminal, and not if NO_COLOR is set (no-color.org)."""
    return not os.environ.get("NO_COLOR") and hasattr(out, "isatty") and out.isatty()


# --- environment --------------------------------------------------------------------------------


@dataclass
class Env:
    site: Site
    kube: KubeClient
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
class PendingReboot:
    """A reboot between its start and the new boot ID."""
    via: str
    old: str
    requested: float  # wall clock
    deadline: float  # monotonic
    timeout: float


@dataclass
class Options:
    site_path: str = ""
    scenario: str = ""
    sets: list[str] = field(default_factory=list)
    yes: bool = False
    out: TextIO = sys.stdout


def _new_run_dir(results: str, run_id: str) -> str:
    """Make results/<run_id>, and point results/latest to it."""
    directory = os.path.join(results, run_id)
    os.makedirs(directory, exist_ok=True)
    latest = os.path.join(results, "latest")
    with contextlib.suppress(OSError):
        os.remove(latest)
    with contextlib.suppress(OSError):
        os.symlink(run_id, latest)
    return directory


class Run:
    """One run of a scenario, or a session. Its files go to `directory` (default: a new run
    directory, runs/<id>, with runs/latest)."""

    def __init__(self,
                 env: Env,
                 scenario: Scenario | str,
                 out: TextIO | None,
                 directory: str = "",
                 path: str = "",
                 params: dict[str, Any] | None = None,
                 yes: bool = False) -> None:
        """scenario: the scenario in the file at path, or only a name (a session, ktest recover)."""
        self.path = path
        self.name = scenario if isinstance(scenario, str) else scenario.name
        self.description = {"name": scenario} if isinstance(scenario, str) else scenario.describe()
        self.site = env.site
        self.nodes = env.nodes
        self.kube = env.kube
        self.ssh = env.ssh
        self.params = params or {}
        self.yes = yes
        suffix = secrets.token_hex(2)
        now = stamp()
        self.label = f"{now}-{suffix}"
        self.id = f"{now}-{self.name}-{suffix}"
        self.dir = directory or _new_run_dir(self.site.results.dir, self.id)
        self._log_file = open(os.path.join(self.dir, "log.txt"), "a", encoding="utf-8")  # noqa: SIM115 - close()
        self.log = Logger(*[o for o in (out, self._log_file) if o is not None])
        self.ansible = Runner(self.site.ansible, self.log.prefixed(""))
        self.j = Journal(os.path.join(self.dir, "undo.jsonl"))
        self.r = Results(self.dir)
        self._lock = threading.Lock()
        self.disrupted: dict[str, bool] = {}
        self.pending_reboots: dict[str, PendingReboot] = {}
        self.ctx = background()  # the context of the SDK calls (connect)
        self.confirmed: dict[str, bool] = {}
        self.collectors: list[Collector] = []
        self.collected = False
        self.cwd = os.path.dirname(self.site.path)  # where local commands (t.shell) run
        self._inventory_once = threading.Lock()
        self._inventory: tuple[dict[str, Any] | None, Exception | None] | None = None

    def write_info(self) -> None:
        """Write site.yaml, params.json and run.json to the run directory."""
        shutil.copyfile(self.site.path, os.path.join(self.dir, "site.yaml"))
        write_json(os.path.join(self.dir, "params.json"), self.params)
        write_json(
            os.path.join(self.dir, "run.json"), {
                "id": self.id,
                "label": self.label,
                "scenario": self.path,
                "meta": self.description,
                "site": self.site.path,
                "cluster": self.kube.host,
                "nodes": [n.to_json() for n in self.nodes],
                "version": version(),
                "started": timestamp(fraction=False),
            })

    def close(self) -> None:
        """Close the log file and the timeline."""
        self.r.close()
        self._log_file.close()

    def start(self, control: str) -> str:
        """Open the SSH connections (control: a directory for their sockets) and record the start.
        Return the start time."""
        self.ssh.multiplex(control)
        self.ssh.warm(self.nodes)
        self.r.event("engine", "scenario.start", "", {"params": self.params})
        return timestamp(fraction=False)

    def end(self, ctx: Context, started: str, collect: bool) -> dict[str, Any]:
        """Run the collectors (if collect) and the undo journal, and write and print the verdicts."""
        self.r.event("engine", "scenario.end", "", None)
        with self._lock:
            collected = self.collected
        if collect and not collected:
            self.collect(ctx)
        left = self.j.run_all(ctx, self.undo, self.log.line)
        try:
            verdicts = self.r.finish(self.name, started, left)
        except OSError as e:
            self.log.line(f"writing verdicts: {e}")
            raise
        print_verdicts(verdicts, self.log.write, self.dir)
        return verdicts

    def node(self, name: str) -> Node:
        for n in self.nodes:
            if n.name == name:
                return n
        raise KtestError(f'unknown node "{name}"')

    # --- execute ---

    def execute(self, parent: Context) -> int:
        """Run the scenario in this process, then the collectors and undo, and write the verdicts."""
        self.log.line(f"run {self.id}: scenario {self.name} params {json.dumps(self.params)}")
        scenario_ctx = parent.child()
        cleanup_ctx = background()
        phase, signals = "scenario", 0

        def on_signal(signum: int, frame: Any) -> None:
            nonlocal phase, signals
            signals += 1
            interrupted.set()  # a sweep stops after this run
            if phase == "scenario":
                phase = "stopping"
                self.log.line("interrupted: the scenario stops, then collectors and undo run"
                              " (send the signal again to stop the cleanup)")
                scenario_ctx.cancel()
                raise Cancelled("interrupted")  # in the scenario code, at the point where it is now
            if signals > 1:
                self.log.line("second signal: the cleanup stops")
                cleanup_ctx.cancel()

        previous = {s: signal.signal(s, on_signal) for s in (signal.SIGINT, signal.SIGTERM)}
        control = tempfile.mkdtemp(prefix="ktest-")
        try:
            started = self.start(control)
            output = _LineWriter(self.log.prefixed("scenario| "))
            try:
                with self.connect(scenario_ctx), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                    runner.run(runner.load(self.path))  # a new import: each run of a sweep starts clean
            except Cancelled:
                pass  # the signal came between two steps of the runner
            except runner.LoadError as e:
                self.r.error(str(e))
            finally:
                output.flush()
            if phase == "stopping":
                self.r.error("interrupted: the scenario was stopped before it finished")
            phase = "cleanup"
            scenario_ctx.cancel()  # background threads of the scenario stop
            verdicts = self.end(cleanup_ctx.with_timeout(30 * 60), started, collect=True)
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
        self.log.line("collecting")
        directory = os.path.join(self.dir, "collect")
        cluster = os.path.join(directory, "cluster")
        os.makedirs(cluster, exist_ok=True)
        cluster_lists = {
            "nodes.json": ListOptions("v1", "Node"),
            "pods.json": ListOptions("v1", "Pod", all_namespaces=True),
            "events.json": ListOptions("v1", "Event", all_namespaces=True),
        }
        for name, opts in cluster_lists.items():
            try:
                items = self.kube.list(ctx, opts)
            except KubeError as e:
                self.log.line(f"collector {name} failed: {e}")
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
                        self.log.line(f"collector {c.node}/{c.name}: {e}")
                        return
                    path = os.path.join(directory, c.node, c.name)
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    try:
                        res = self.ssh.run(ctx.with_timeout(300), n, c.cmd, c.sudo)
                    except Exception as e:
                        self.log.line(f"collector {c.node}/{c.name} failed: {e}")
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
            "health": self.site.health,
            "run_dir": self.dir,
            "scenario": self.name,
            "params": self.params
        })

    def error(self, message: str) -> None:
        self.r.error(message)

    def log_line(self, message: str) -> None:
        self.log.line(message)

    def event(self, name: str, node: str | None = None, attrs: dict[str, Any] | None = None) -> None:
        self.r.event("scenario", name, (node or ""), attrs)

    def check(self, name: str, ok: bool, severity: str = "fail", node: str | None = None, evidence: Any = None) -> None:
        severity = severity or "fail"
        if severity not in ("fail", "warn"):
            raise KtestError("severity must be fail or warn")
        verdict = self.r.check(name, ok, severity, (node or ""), evidence)
        self.log.line(f"check {verdict}: {name}")

    def write_artifact(self, name: str, content: str) -> str:
        if not is_local(name):
            raise KtestError("artifact name must be a relative path inside the run dir")
        path = os.path.join(self.dir, "artifacts", os.path.normpath(name))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
        except OSError as e:
            raise KtestError(f"writing {path}: {e.strerror or e}") from None
        return path

    def register_collector(self, node: str, name: str, cmd: str, sudo: bool = True) -> None:
        self.node(node)
        if not is_local(name):
            raise KtestError("collector name must be a relative path")
        with self._lock:
            self.collectors.append(Collector(name, node, cmd, sudo))

    def node_list(self) -> list[Node]:
        return list(self.nodes)

    def inventory(self) -> Any:
        """The node groups and vars from the Ansible inventory of the site, read on first use."""
        with self._inventory_once:
            if self._inventory is None:
                try:
                    self._inventory = (self.ansible.inventory(), None)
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
             timeout: float = 60,
             stdin: str | bytes | None = None,
             undo_cmd: str | None = None) -> Result:
        """Run cmd on the node. With undo_cmd, the undo is in the journal before cmd runs."""
        n = self.node(node)
        undo_id = 0
        if undo_cmd:
            undo_id = self.j.push(f"exec on {n.name}: {truncate(undo_cmd, 200)}", undo.exec_(n.name, undo_cmd, sudo))
        res = self.ssh.run(self.ctx.with_timeout(timeout), n, cmd, sudo, stdin or "")
        return Result(res.rc, res.stdout, res.stderr, res.duration, Handle([undo_id]))

    def boot_id(self, node: str) -> str:
        return self.ssh.boot_id(self.ctx.with_timeout(30), self.node(node))

    def confirm(self, node: str) -> None:
        """Ask on the terminal before a reboot (confirm_reboot), unless --yes."""
        if self.yes or not self.site.confirm_reboot:
            return
        with self._lock:
            if self.confirmed.get(node):
                return
        try:
            tty = open("/dev/tty", "r+", encoding="utf-8")  # noqa: SIM115
        except OSError:
            raise GuardRefused(f"a reboot of {node} needs confirmation and there is no terminal: pass --yes") from None
        with tty:
            tty.write(f"\n>>> reboot node {node}. Proceed? [y/N] ")
            tty.flush()
            words = tty.readline().split()
        answer = words[0] if words else ""
        if answer not in ("y", "Y", "yes"):
            raise GuardRefused(f"the reboot of {node} was not confirmed")
        with self._lock:
            self.confirmed[node] = True

    # --- reboots ---

    def disrupt(self, n: Node) -> None:
        """Mark a node disrupted until a wait.node_ready on it succeeds; one node at a time."""
        with self._lock:
            others = [name for name in self.disrupted if name != n.name]
            if others:
                raise GuardRefused(
                    f"reboot of {n.name} refused: {others[0]} is still disrupted (wait.node_ready on it first)")
            self.disrupted[n.name] = True

    def reboot_begin(self, node: str, via: str, timeout: float) -> None:
        """Step 1 of node.reboot(): check the guards and read the boot ID. Step 2, the start of the
        reboot, is the reboot method in the test."""
        n = self.node(node)
        seconds_left = timeout
        self.confirm(n.name)
        self.disrupt(n)
        try:
            old = self.ssh.boot_id(self.ctx.with_timeout(30), n)
        except Exception as e:
            raise KtestError(f"reading boot ID before the reboot: {e}") from None
        pending = PendingReboot(via, old, time.time(), time.monotonic() + seconds_left, seconds_left)
        self.log.line(f"rebooting {n.name} via {via} (boot_id {old})")
        self.r.event("engine", "reboot.requested", n.name, {"backend": via, "boot_id": old})
        with self._lock:
            self.pending_reboots[n.name] = pending

    def reboot_end(self, node: str, error: str = "") -> Boot:
        """Step 3: wait for a new boot ID. If the reboot method failed (error), the reboot did not start."""
        ctx = self.ctx
        n = self.node(node)
        with self._lock:
            pending = self.pending_reboots.pop(n.name, None)
        if pending is None:
            raise KtestError(f"no reboot of {n.name} was started")
        if error:
            self.r.event("engine", "reboot.failed", n.name, {"backend": pending.via, "error": truncate(error, 300)})
            raise KtestError(f"reboot of {n.name} via {pending.via}: {error}")
        return self.await_reboot(ctx, n, pending)

    def await_reboot(self, ctx: Context, n: Node, pending: PendingReboot) -> Boot:
        """Succeeds only when the node answers with a different boot ID."""
        issued = timestamp()
        self.r.event("engine", "reboot.issued", n.name, None)
        down: str | None = None
        first = True
        while True:
            if time.monotonic() > pending.deadline:
                raise KtestError(f"reboot of {n.name}: boot ID still {pending.old} after {pending.timeout:g}s"
                                 f" (down seen: {'yes' if down else 'no'})")
            # Check before the sleep: some reboot methods return only when the node is back.
            if not first:
                e = ctx.sleep(3)
                if e is not None:
                    raise KtestError(str(e))
            first = False
            try:
                bid = self.ssh.boot_id(ctx.with_timeout(15), n)
            except Exception:
                if down is None:
                    down = timestamp()
                    self.r.event("engine", "node.unreachable", n.name, None)
                    self.log.line(f"{n.name} is down")
                continue
            if bid != pending.old:
                up = timestamp()
                self.r.event("engine", "node.booted", n.name, {"boot_id": bid})
                self.log.line(f"{n.name} is back with boot_id {bid},"
                              f" {time.time() - pending.requested:.0f}s after the reboot was requested")
                return Boot(n.name, pending.old, bid, issued, down, up)

    # --- cluster ---

    def k8s_apply(self, manifest: str, with_undo: bool = True) -> list[int]:
        """Apply the objects in the manifest. Return the undo IDs."""
        ctx = self.ctx
        try:
            objs = decode(manifest)
        except KubeError as e:
            raise KtestError(str(e)) from None
        undo_ids: list[int] = []
        for obj in objs:
            ref = self.kube.ref_of(ctx, obj)
            if with_undo:
                owner, exists = self.kube.owner(ctx, ref)
                if exists and owner != self.label:
                    raise GuardRefused(f"{ref} already exists and was not created by this run; undo would delete it."
                                       " Pass undo=False to change it without undo")
            self.r.event("engine", "k8s.apply", "", {"ref": str(ref)})
            if with_undo:
                undo_ids.append(self.j.push(f"delete {ref}", undo.k8s_delete(ref.to_json())))
            self.kube.apply(ctx, obj, self.label if with_undo else "")
        return undo_ids

    def k8s_get(self, api_version: str, kind: str, name: str, namespace: str | None = None) -> dict[str, Any] | None:
        return self.kube.get(self.ctx, Ref(api_version, kind, name, namespace or ""))

    def k8s_list(self,
                 api_version: str,
                 kind: str,
                 namespace: str | None = None,
                 all_namespaces: bool = False,
                 label_selector: str | None = None,
                 field_selector: str | None = None) -> list[dict[str, Any]]:
        opts = ListOptions(api_version, kind, namespace or "", all_namespaces, label_selector or "", field_selector
                           or "")
        return self.kube.list(self.ctx, opts)

    def k8s_patch(self,
                  api_version: str,
                  kind: str,
                  name: str,
                  patch: Any,
                  namespace: str | None = None,
                  type: str = "merge",
                  undo_patch: Any = None) -> int:
        """Patch the object. Return the undo ID (0: no undo)."""
        ctx = self.ctx
        ref = Ref(api_version, kind, name, namespace or "")
        self.r.event("engine", "k8s.patch", "", {"ref": str(ref), "patch": patch})
        undo_id = 0
        if undo_patch is not None:
            undo_id = self.j.push(f"patch {ref} back", undo.k8s_patch(ref.to_json(), type, undo_patch))
        self.kube.patch(ctx, ref, type, patch)
        return undo_id

    def k8s_delete(self, api_version: str, kind: str, name: str, namespace: str | None = None, wait: float = 0) -> None:
        ctx = self.ctx
        ref = Ref(api_version, kind, name, namespace or "")
        self.r.event("engine", "k8s.delete", "", {"ref": str(ref)})
        self.kube.delete(ctx, ref, wait)

    def play(self,
             play: str,
             limit: str | None = None,
             vars: dict[str, Any] | None = None,
             undo_play: str | None = None,
             undo_limit: str | None = None,
             undo_vars: dict[str, Any] | None = None,
             env: dict[str, str] | None = None) -> int:
        """Run the play. Return the undo ID (0: no undo)."""
        ctx = self.ctx
        self.ansible.available()
        path = self.ansible.resolve(play)
        if not os.path.exists(path):
            raise KtestError(f"play {play}: {path} does not exist")
        self.r.event("engine", "ansible.play", limit or "", {"play": play, "vars": vars})
        undo_id = 0
        if undo_play or undo_vars is not None:
            back = undo_play or play
            back_limit = undo_limit or limit or ""
            undo_id = self.j.push(f"play {back} limit={back_limit} vars={json.dumps(undo_vars)}",
                                  undo.ansible(back, back_limit, undo_vars, env))
        self.ansible.play(ctx, play, limit or "", vars, env)
        return undo_id

    def undo_run(self, undo_id: int) -> None:
        ctx = self.ctx
        self.j.run_one(ctx, undo_id, self.undo)

    def undo(self, ctx: Context, a: UndoAction) -> None:
        """Perform one journalled undo action."""
        if a.get("k8s_delete"):
            self.kube.delete(ctx, Ref.from_json(a["k8s_delete"]), UNDO_DELETE_WAIT, self.log.line)
        elif a.get("k8s_patch"):
            body = a["k8s_patch"]
            self.kube.patch(ctx, Ref.from_json(body.get("ref") or {}), str(body.get("type") or ""), body.get("patch"))
        elif a.get("ansible"):
            body = a["ansible"]
            self.ansible.play(ctx, str(body.get("play") or ""), str(body.get("limit") or ""), body.get("vars"),
                              body.get("env"))
        elif a.get("exec"):
            body = a["exec"]
            n = self.node(str(body.get("node") or ""))
            res = self.ssh.run(ctx.with_timeout(300), n, str(body.get("cmd") or ""), bool(body.get("sudo")))
            if res.rc != 0:
                raise KtestError(f"rc={res.rc} {truncate(res.stderr, 500)}")
        else:
            raise KtestError("empty undo action")

    # --- waits ---

    def wait_node_ready(self, node: str, timeout: float, boot_id: str | None = None) -> WaitResult:
        ctx = self.ctx
        n = self.node(node)
        start = reported = time.monotonic()
        last: Any = None
        while True:
            status = "the API does not answer"
            try:
                st = self.kube.node_status(ctx, n.name)
            except KubeError as e:
                last = str(e)
            else:
                last = st.to_json()
                if st.ready and (not boot_id or st.boot_id == boot_id):
                    with self._lock:
                        self.disrupted.pop(n.name, None)
                    self.r.event("engine", "node.ready", n.name, {"boot_id": st.boot_id})
                    return WaitResult(True, time.monotonic() - start, last)
                status = "Ready, old boot" if st.ready else "not Ready"
            if time.monotonic() - reported >= PROGRESS_EVERY:
                reported = time.monotonic()
                self.log.line(progress_line(f"{n.name} Ready", reported - start, timeout, status))
            if time.monotonic() - start > timeout:
                return WaitResult(False, time.monotonic() - start, last)
            e = ctx.sleep(2)
            if e is not None:
                raise KtestError(str(e))

    def wait_pods_settled(self, node: str, timeout: float, interval: float, namespace: str | None = None) -> WaitResult:
        ctx = self.ctx
        n = self.node(node)
        start = reported = time.monotonic()
        while True:
            state: dict[str, Any] = {}
            settled = False
            try:
                states = self.kube.pods_on_node(ctx, n.name, (namespace or ""))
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
                return WaitResult(True, time.monotonic() - start, state)
            if time.monotonic() - reported >= PROGRESS_EVERY:
                reported = time.monotonic()
                status = state.get("summary") or state.get("error")
                self.log.line(progress_line(f"pods settled on {n.name}", reported - start, timeout, status))
            if time.monotonic() - start > timeout:
                return WaitResult(False, time.monotonic() - start, state)
            e = ctx.sleep(interval)
            if e is not None:
                raise KtestError(str(e))

    def metric(self, name: str, value: float, unit: str | None = None, node: str | None = None) -> None:
        if not name:
            raise KtestError("metric needs a name")
        self.r.metric(name, value, (unit or ""), (node or ""))

    # --- local commands ---

    def local_exec(self,
                   cmd: str,
                   timeout: float = 60,
                   env: dict[str, str] | None = None,
                   stream: bool = False) -> Result:
        """sh -c cmd on this machine, in the site file's directory. With stream, each output line
        also goes to the run log."""
        ctx = self.ctx
        self.r.event("engine", "local.exec", "", {"cmd": truncate(cmd, 300)})
        environ = dict(os.environ)
        environ.update(env or {})
        on_line = self.log.prefixed("local| ") if stream else None
        done = run_command(ctx.with_timeout(timeout), ["sh", "-c", cmd], cwd=self.cwd, env=environ, on_line=on_line)
        return Result(done.rc if done.rc >= 0 else -1, done.stdout.decode(errors="replace"),
                      done.stderr.decode(errors="replace"), done.duration)

    def health_report(self, phase: str, findings: list[dict[str, Any]]) -> None:
        """Record the health findings of a phase. Empty texts are left out."""
        self.r.health([{"phase": phase, **{k: v for k, v in f.items() if v != ""}} for f in findings])

    def collect_run(self) -> None:
        """Run the collectors now (before recovery changes the state they should capture)."""
        ctx = self.ctx
        with self._lock:
            already = self.collected
            self.collected = True
        if not already:
            self.collect(ctx)

    def run_status(self) -> tuple[int, int]:
        """The number of failed checks and of errors."""
        return self.r.counts()

    def undo_release(self, undo_id: int) -> None:
        """Remove an undo entry and do not run it."""
        self.j.release(undo_id)

    def pull(self, node: str, remote: str, local: str, timeout: float) -> None:
        """Copy the files in a node directory here (tar over SSH)."""
        n = self.node(node)
        res = self.ssh.run(self.ctx.with_timeout(timeout), n, f"tar -C {quote(remote)} -cf - .", True)
        if res.rc != 0:
            raise KtestError(f"reading {remote} on {n.name}: rc={res.rc} {res.stderr.strip()}")
        os.makedirs(local, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(res.raw_stdout), mode="r:") as tar:
            for member in tar:
                name = os.path.normpath(member.name)
                if not member.isreg() or not is_local(name):
                    continue
                f = tar.extractfile(member)
                if f is None:
                    continue
                path = os.path.join(local, name)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as out:
                    out.write(f.read())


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


def run_scenario(ctx: Context, env: Env, path: str, scenario: Scenario, params: dict[str, Any],
                 opts: Options) -> tuple[int, str]:
    """A described scenario against a loaded environment: the exit code and run dir."""
    r = Run(env, scenario, opts.out, path=path, params=params, yes=opts.yes)
    try:
        r.write_info()
        return r.execute(ctx), r.dir
    finally:
        r.close()


def run(ctx: Context, opts: Options) -> int:
    scenario = os.path.abspath(opts.scenario)
    described = describe(scenario)
    params = resolve_params(described, opts.sets)
    env = load_env(ctx, opts.site_path, opts.out)
    code, _ = run_scenario(ctx, env, scenario, described, params, opts)
    return code


def health(ctx: Context, site_path: str, out: TextIO) -> int:
    """The built-in health scenario: the site's recipes are checked before it and what is broken is fixed."""
    return run(
        ctx,
        Options(site_path=site_path,
                scenario=os.path.join(sdk_path(), "ktest", "builtin", "health_check.py"),
                yes=True,
                out=out))
