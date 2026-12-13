"""The run of one test. Run runs the Python test in this process and answers its SDK calls (the
public methods of Run). On each exit path, it runs the collectors and the undo journal. Then it
writes the verdicts."""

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
import tempfile
import threading
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from typing import Any, TextIO, override

import click

from ktest_api import Cancelled, KtestError, seconds
from ktest_api.engine.engine import Engine, Env, ask_on_terminal, is_local
from ktest_api.engine.engine import load_env as api_load_env
from ktest_api.engine.kube import KubeError, ListOptions
from ktest_api.engine.proc import Canceled, Context, background
from ktest_api.engine.site import Node

from .. import _run, runner
from .._paths import sdk_path
from .._scenario import Scenario, _Missing
from .results import EXIT_CODES, Results, print_verdicts, timestamp, write_json
from .site import Settings
from .site import load as load_site

# A signal sets this event when it stops a run. Then the sweep stops and does not continue.
interrupted = threading.Event()


def version() -> str:
    """The version of the ktest package (in run.json). A checkout also has a version: uv sync installs the package."""
    try:
        return importlib.metadata.version("ktest")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def stamp() -> str:
    """The current time as a part of a run directory name: 20261207T100000Z."""
    return datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")


# --- params -------------------------------------------------------------------------------------


class ParamError(Exception):
    pass


BOOLS = {"true": True, "yes": True, "on": True, "1": True, "false": False, "no": False, "off": False, "0": False}


def convert(typ: str, raw: str) -> Any:
    """A --set value, converted to the type of the param. A duration stays a string."""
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
            raise ParamError(f'--set "{s}": use the format key=value')
        if key not in scenario.params:
            raise ParamError(
                f"--set {key}: test {scenario.name} has no such param (params: {', '.join(sorted(scenario.params))})")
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
    """The test in a file: its name, docstring and params."""
    try:
        return runner.load(path)
    except runner.LoadError as e:
        raise ParamError(str(e)) from None


# --- logging -----------------------------------------------------------------------------------

DETAIL = " " * 11  # the indent of the detail lines below a log line: the width of the time, and two more
MAX_EVIDENCE = 300  # the maximum number of evidence characters in the log. verdicts.json has all the evidence.


def explain_lines(compared: dict[str, Any] | None, evidence: Any) -> list[str]:
    """The detail lines of a check that does not pass: the expression, the values of its names, and
    the evidence as JSON."""
    lines: list[str] = []
    if compared:
        lines.append(str(compared["expression"]))
        values = {str(k): str(v) for k, v in compared["values"].items()}
        width = max((len(k) for k in values), default=0)
        lines += [f"{k:<{width}} = {v}" for k, v in values.items()]
    if evidence is not None:
        text = json.dumps(evidence, default=str)
        lines.append("evidence: " + (text if len(text) <= MAX_EVIDENCE else text[:MAX_EVIDENCE - 3] + "..."))
    return lines


class Logger:
    """Writes lines with the time to the terminal and to log.txt."""

    def __init__(self, *outs: TextIO) -> None:
        self._outs = outs
        self._lock = threading.RLock()  # the signal handler writes on the thread that can hold the lock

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
    (re.compile(r"^\[.*\]$"), "cyan", True),  # a step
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
    """True if out is a terminal and NO_COLOR is not set (no-color.org). Only a terminal gets colors."""
    return not os.environ.get("NO_COLOR") and hasattr(out, "isatty") and out.isatty()


# --- environment --------------------------------------------------------------------------------


@dataclass
class RunEnv(Env):
    """The environment of a run: the ktest_api environment and the ktest settings."""
    settings: Settings


def load_env(ctx: Context, site_path: str, warn: TextIO) -> RunEnv:
    """Load the site file, connect to the cluster and resolve the nodes."""
    site, settings = load_site(site_path)
    env = api_load_env(ctx, site, warn)
    return RunEnv(env.site, env.kube, env.ssh, env.nodes, settings)


# --- the run -----------------------------------------------------------------------------------


@dataclass
class Collector:
    name: str
    node: str
    cmd: str
    sudo: bool


@dataclass
class Options:
    site_path: str = ""
    scenario: str = ""
    sets: list[str] = field(default_factory=list)
    yes: bool = False
    out: TextIO = sys.stdout
    health_recipes: bool = True  # False: the run does not use the health recipes (a run in a parallel group)


def _new_run_dir(results: str, run_id: str) -> str:
    """Make the directory results/<run_id>. Make results/latest point to it."""
    directory = os.path.join(results, run_id)
    os.makedirs(directory, exist_ok=True)
    latest = os.path.join(results, "latest")
    with contextlib.suppress(OSError):
        os.remove(latest)
    with contextlib.suppress(OSError):
        os.symlink(run_id, latest)
    return directory


class Run:
    """One run of a test, or a session. Its files go to `directory` (default: a new run
    directory, runs/<id>, with runs/latest)."""

    def __init__(self,
                 env: RunEnv,
                 scenario: Scenario | str,
                 out: TextIO | None,
                 directory: str = "",
                 path: str = "",
                 params: dict[str, Any] | None = None,
                 yes: bool = False,
                 health_recipes: bool = True) -> None:
        """scenario: the test in the file at path, or only a name (ktest recover).
        health_recipes=False: the run does not use the health recipes. The sweep runs them before and
        after a group of parallel runs."""
        self.path = path
        self.name = scenario if isinstance(scenario, str) else scenario.name
        self.description = {"name": scenario} if isinstance(scenario, str) else scenario.describe()
        self.site = env.site
        self.settings = env.settings
        self.nodes = env.nodes
        self.kube = env.kube
        self.ssh = env.ssh
        self.params = params or {}
        self.yes = yes
        self.health_recipes = health_recipes
        suffix = secrets.token_hex(2)
        now = stamp()
        self.label = f"{now}-{suffix}"
        self.id = f"{now}-{self.name}-{suffix}"
        self.dir = directory or _new_run_dir(self.settings.results.dir, self.id)
        self._log_file = open(os.path.join(self.dir, "log.txt"), "a", encoding="utf-8")  # noqa: SIM115 - close()
        self.log = Logger(*[o for o in (out, self._log_file) if o is not None])
        self.r = Results(self.dir)
        self.engine = Engine(env.site,
                             env.kube,
                             env.ssh,
                             env.nodes,
                             os.path.join(self.dir, "undo.jsonl"),
                             self.label,
                             log=self.log.line,
                             event=lambda name, node, attrs: self.r.event("engine", name, node, attrs),
                             confirm=self.confirm)
        self._lock = threading.Lock()
        self._ask = ask_on_terminal(": pass --yes")
        self.collectors: list[Collector] = []
        self.collected = False

    @property
    def ctx(self) -> Context:
        """The context of the SDK calls (connect)."""
        return self.engine.ctx

    def node(self, name: str) -> Node:
        return self.engine.node(name)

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
        self.engine.open(control)
        self.r.event("engine", "scenario.start", "", {"params": self.params})
        return timestamp(fraction=False)

    def end(self, ctx: Context, started: str, collect: bool) -> dict[str, Any]:
        """Run the collectors (if collect) and the undo journal. Then write and print the verdicts."""
        self.r.event("engine", "scenario.end", "", None)
        with self._lock:
            collected = self.collected
        if collect and not collected:
            self.collect(ctx)
        left = self.engine.undo_all(ctx)
        try:
            verdicts = self.r.finish(self.name, started, left)
        except OSError as e:
            self.log.line(f"cannot write the verdicts: {e}")
            raise
        print_verdicts(verdicts, self.log.write, self.dir)
        return verdicts

    # --- execute ---

    def execute(self, parent: Context) -> int:
        """Run the test in this process. Then run the collectors and the undo journal. Write the verdicts."""
        self.log.line(f"run {self.id}: test {self.name} params {json.dumps(self.params)}")
        scenario_ctx = parent.child()
        cleanup_ctx = background()
        phase, signals = "scenario", 0

        def on_signal(signum: int, frame: Any) -> None:
            nonlocal phase, signals
            signals += 1
            interrupted.set()  # a sweep stops after this run
            if phase == "scenario":
                phase = "stopping"
                self.log.line("interrupted: the test stops. Then the collectors and the undo run"
                              " (send the signal again to stop them)")
                scenario_ctx.cancel()
                raise Cancelled("interrupted")  # in the test code, at the line that runs now
            if signals > 2:  # a forced stop: no wait for a thread or a lock
                os.write(2,
                         f"third signal: ktest stops now. The undo is incomplete: ktest recover {self.dir}\n".encode())
                os._exit(128 + signum)
            if signals > 1:
                self.log.line("second signal: the collectors and the undo stop (send the signal again to stop now)")
                cleanup_ctx.cancel()

        previous = {s: signal.signal(s, on_signal) for s in (signal.SIGINT, signal.SIGTERM)}
        control = tempfile.mkdtemp(prefix="ktest-")
        try:
            started = self.start(control)
            output = _LineWriter(self.log.prefixed("scenario| "))
            try:
                with self.connect(scenario_ctx), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                    runner.run(runner.load(self.path))  # a new import: each run of a sweep starts with new module state
            except Cancelled:
                pass  # the signal arrived between two steps of the runner
            except runner.LoadError as e:
                self.r.error(str(e))
            finally:
                output.flush()
            if phase == "stopping":
                self.r.error("interrupted: a signal stopped the test before its end")
            phase = "cleanup"
            scenario_ctx.cancel()  # the background threads of the test stop
            verdicts = self.end(cleanup_ctx.with_timeout(30 * 60), started, collect=True)
            return EXIT_CODES[str(verdicts["status"])]
        finally:
            self.engine.close()
            shutil.rmtree(control, ignore_errors=True)
            for s, h in previous.items():
                signal.signal(s, h)

    @contextlib.contextmanager
    def connect(self, ctx: Context) -> Generator[None]:
        """Make this run the engine of the SDK calls in this process, while the block runs. The SDK
        calls use ctx: when ctx ends, the calls raise Cancelled."""
        self.engine.ctx = ctx
        _run.attach(self)
        try:
            yield
        finally:
            _run.attach(None)

    def collect(self, ctx: Context) -> None:
        """Run the registered collectors and the default collectors. Log each failure, and continue."""
        self.log.write("\n[collecting]\n")
        directory = os.path.join(self.dir, "collect")
        cluster = os.path.join(directory, "cluster")
        os.makedirs(cluster, exist_ok=True)
        cluster_lists = {
            "nodes.json": ListOptions("v1", "Node"),
            "pods.json": ListOptions("v1", "Pod", all_namespaces=True),
            "events.json": ListOptions("v1", "Event", all_namespaces=True),
        }
        for name, opts in cluster_lists.items():
            if ctx.err() is not None:
                self.log.line("the collectors stop: a signal cancelled them")
                return
            try:
                items = self.kube.list(ctx, opts)
            except (KubeError, Canceled) as e:
                self.log.line(f"collector {name} failed: {e}")
                continue
            write_json(os.path.join(cluster, name), items)
        with self._lock:
            collectors = list(self.collectors)
        slots: dict[str, threading.Semaphore] = {}  # at most 4 collectors at the same time on each node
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
            "health": self.settings.health if self.health_recipes else [],
            "run_dir": self.dir,
            "scenario": self.name,
            "params": self.params
        })

    def error(self, message: str) -> None:
        self.r.error(message)

    def log_line(self, message: str) -> None:
        self.log.line(message)

    def event(self, name: str, node: str | None = None, attrs: dict[str, Any] | None = None) -> None:
        if name == "step.begin":  # an empty line, then the step name with no time
            self.log.write(f"\n[{(attrs or {}).get('step', '')}]\n")
        self.r.event("scenario", name, (node or ""), attrs)

    def check(self,
              name: str,
              ok: bool,
              severity: str = "fail",
              node: str | None = None,
              evidence: Any = None,
              compared: dict[str, Any] | None = None) -> None:
        """Record a check. For a check that does not pass, the log also shows `compared` (the
        expression and the values of its names) and the evidence."""
        severity = severity or "fail"
        if severity not in ("fail", "warn"):
            raise KtestError("the severity must be fail or warn")
        verdict = self.r.check(name, ok, severity, (node or ""), evidence, compared)
        self.log.line(f"check {verdict}: {name}")
        if verdict != "pass":
            self.log.write("".join(f"{DETAIL}{line}\n" for line in explain_lines(compared, evidence)))

    def write_artifact(self, name: str, content: str) -> str:
        if not is_local(name):
            raise KtestError("the artifact name must be a relative path in the run directory")
        path = os.path.join(self.dir, "artifacts", os.path.normpath(name))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
        except OSError as e:
            raise KtestError(f"cannot write {path}: {e.strerror or e}") from None
        return path

    def register_collector(self, node: str, name: str, cmd: str, sudo: bool = True) -> None:
        self.node(node)
        if not is_local(name):
            raise KtestError("the collector name must be a relative path")
        with self._lock:
            self.collectors.append(Collector(name, node, cmd, sudo))

    def confirm(self, node: str) -> None:
        """Ask on the terminal before a reboot (confirm_reboot), unless --yes."""
        if not self.yes and self.settings.confirm_reboot:
            self._ask(node)

    def metric(self, name: str, value: float, unit: str | None = None, node: str | None = None) -> None:
        if not name:
            raise KtestError("a metric must have a name")
        self.r.metric(name, value, (unit or ""), (node or ""))

    def health_report(self, phase: str, findings: list[dict[str, Any]]) -> None:
        """Record the health findings of a phase. The record leaves out empty texts."""
        self.r.health([{"phase": phase, **{k: v for k, v in f.items() if v != ""}} for f in findings])

    def collect_run(self) -> None:
        """Run the collectors now, before the recovery changes the state that they record."""
        ctx = self.ctx
        with self._lock:
            already = self.collected
            self.collected = True
        if not already:
            self.collect(ctx)

    def run_status(self) -> tuple[int, int]:
        """The number of failed checks and of errors."""
        return self.r.counts()


def _write(path: str, text: str) -> None:
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError:
        pass


class _LineWriter(io.TextIOBase):
    """A text stream that sends each complete line to a function (the print output of the test)."""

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


def run_scenario(ctx: Context, env: RunEnv, path: str, scenario: Scenario, params: dict[str, Any],
                 opts: Options) -> tuple[int, str]:
    """Run a described test against a loaded environment. Return the exit code and the run directory."""
    r = Run(env, scenario, opts.out, path=path, params=params, yes=opts.yes, health_recipes=opts.health_recipes)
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
    """Run the built-in health test. The health recipes of the site check the system and fix the problems."""
    return run(
        ctx,
        Options(site_path=site_path,
                scenario=os.path.join(sdk_path(), "ktest", "builtin", "health_check.py"),
                yes=True,
                out=out))
