"""The run of one test. Run runs the Python test in this process and answers its SDK calls (the
public methods of Run). Then it runs the collectors and writes the verdicts. It changes nothing on
the site: the test cleans up its own resources."""

import contextlib
import copy
import datetime
import importlib.metadata
import io
import json
import logging
import os
import re
import secrets
import shutil
import signal
import sys
import threading
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from typing import Any, TextIO, override

import click
import ktest_api
from ktest_api import Node, Platform, seconds

from .. import _run, runner
from .._run import Cancelled
from .._scenario import Scenario, _Missing
from .results import EXIT_CODES, Results, print_verdicts, timestamp, write_json
from .site import Site, platform_keywords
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
            f"not {'a duration' if typ == 'duration' else 'an int' if typ == 'int' else 'a float'}: {raw!r}"
        ) from None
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
                f"--set {key}: test {scenario.name} has no such param (params: {', '.join(sorted(scenario.params))})"
            )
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
        lines.append("evidence: " + (text if len(text) <= MAX_EVIDENCE else text[: MAX_EVIDENCE - 3] + "..."))
    return lines


LOGGERS = ("ktest_api", "ktest")


class LogHandler(logging.Handler):
    """Sends each record of the loggers in LOGGERS to the log of a run, as one line with the time."""

    def __init__(self, line: Callable[[str], None]) -> None:
        super().__init__(logging.INFO)
        self.line = line

    @override
    def emit(self, record: logging.LogRecord) -> None:
        self.line(record.getMessage())


class Logger:
    """Writes lines with the time to the terminal and to log.txt."""

    def __init__(self, *outs: TextIO) -> None:
        self._outs = outs
        self._lock = threading.RLock()  # the signal handler writes on the thread that can hold the lock

    def line(self, s: str) -> None:
        """Write s with the time. An empty s writes an empty line, without the time."""
        s = s.rstrip("\n")
        self.write(f"{time.strftime('%H:%M:%S')} {s}\n" if s else "\n")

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
        body = line[time_part.end() :] if time_part else line
        for pattern, color, bold in _COLORS:
            body = pattern.sub(lambda m, c=color, b=bold: click.style(m.group(0), fg=c or None, bold=b), body, count=1)
        lines.append((click.style(time_part.group(0), fg="bright_black") if time_part else "") + body)
    return "\n".join(lines)


def is_terminal(out: TextIO) -> bool:
    """True if out is a terminal and NO_COLOR is not set (no-color.org). Only a terminal gets colors."""
    return not os.environ.get("NO_COLOR") and hasattr(out, "isatty") and out.isatty()


# --- environment --------------------------------------------------------------------------------


@dataclass
class RunEnv:
    """The environment of the runs of one command: the site file, and the platform that it opens.
    Close the platform at the end (env.platform.close(), or `with env.platform:`)."""

    site: Site
    platform: Platform


def load_env(site_path: str) -> RunEnv:
    """Load the site file, connect to the cluster and read the nodes of the inventory.

    Raises SiteError if the site file is not valid, and ktest_api.Error if the cluster or the inventory
    cannot be read."""
    site = load_site(site_path)
    return RunEnv(site, Platform(**platform_keywords(site)))


def is_local(name: str) -> bool:
    """True if name is a relative path that stays in its directory."""
    return bool(name) and not os.path.isabs(name) and not os.path.normpath(name).startswith("..")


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
    out: TextIO = sys.stdout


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

    def __init__(
        self,
        env: RunEnv,
        scenario: Scenario | str,
        out: TextIO | None,
        directory: str = "",
        path: str = "",
        params: dict[str, Any] | None = None,
    ) -> None:
        """scenario: the test in the file at path, or only a name."""
        self.path = path
        self.name = scenario if isinstance(scenario, str) else scenario.name
        self.description = {"name": scenario} if isinstance(scenario, str) else scenario.describe()
        self.site = env.site
        self.platform = env.platform
        self.params = params or {}
        self.id = f"{stamp()}-{self.name}-{secrets.token_hex(2)}"  # the run directory; not for resource names
        self.dir = directory or _new_run_dir(self.site.results.dir, self.id)
        self._log_file = open(os.path.join(self.dir, "log.txt"), "a", encoding="utf-8")  # noqa: SIM115 - close()
        self.log = Logger(*[o for o in (out, self._log_file) if o is not None])
        self._handler = LogHandler(self.log.line)
        for name in LOGGERS:  # the log of ktest-api and of the test goes to the terminal and log.txt
            logging.getLogger(name).addHandler(self._handler)
            logging.getLogger(name).setLevel(logging.INFO)
        logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
        self.r = Results(self.dir)
        self._lock = threading.Lock()
        self._signals = 0  # the signals that arrived during execute
        self.collectors: list[Collector] = []

    def node(self, name: str) -> Node:
        """The node with this name. Raises ktest_api.NotFound if no node in the inventory has the name."""
        found = self.platform.node(name)
        if found is None:
            raise ktest_api.NotFound(f"no node {name!r} in the inventory")
        return found

    def write_info(self) -> None:
        """Write site.yaml, params.json and run.json to the run directory."""
        shutil.copyfile(self.site.path, os.path.join(self.dir, "site.yaml"))
        write_json(os.path.join(self.dir, "params.json"), self.params)
        write_json(
            os.path.join(self.dir, "run.json"),
            {
                "id": self.id,
                "scenario": self.path,
                "meta": self.description,
                "site": self.site.path,
                "cluster": self.platform.k8s.host,
                "nodes": [_node_json(n) for n in self.platform.nodes],
                "version": version(),
                "started": timestamp(fraction=False),
            },
        )

    def close(self) -> None:
        """Close the log file and the timeline."""
        self.r.close()
        for name in LOGGERS:
            logging.getLogger(name).removeHandler(self._handler)
        self._log_file.close()

    def start(self) -> str:
        """Record the start. Return the start time."""
        self.r.event("run", "scenario.start", "", {"params": self.params})
        return timestamp(fraction=False)

    def end(self, started_at: str, started: bool, completed: bool) -> dict[str, Any]:
        """Run the collectors. Then write and print the verdicts."""
        self.r.event("run", "scenario.end", "", {"completed": completed})
        self.collect()
        try:
            verdicts = self.r.finish(self.name, started_at, started, completed)
        except OSError as e:
            self.log.line(f"cannot write the verdicts: {e}")
            raise
        print_verdicts(verdicts, self.log.write, self.dir)
        return verdicts

    # --- execute ---

    def execute(self) -> int:
        """Run the test in this process. Then run the collectors and write the verdicts.

        Signals (SIGINT, SIGTERM): the first raises Cancelled in the test code at once. A running
        command stops, and the finally blocks of the test run. The second raises Cancelled again: it
        stops the finally blocks or the collectors. The third exits at once."""
        self.log.line(f"run {self.id}: test {self.name} params {json.dumps(self.params)}")
        self._signals = 0
        previous = {s: signal.signal(s, self._on_signal) for s in (signal.SIGINT, signal.SIGTERM)}
        started = completed = False
        try:
            started_at = self.start()
            output = _LineWriter(self.log.prefixed("scenario| "))
            try:
                scenario = runner.load(self.path)  # a new import: each run of a sweep starts with new module state
                started = True
                with self.attached(), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                    completed = runner.run(scenario)
            except Cancelled:
                pass  # the signal arrived between two steps of the runner
            except runner.LoadError as e:
                self.r.error(str(e))
            finally:
                output.flush()
            if started and not completed and self._signals:
                self.r.error("interrupted: a signal stopped the test before its end")
            try:
                verdicts = self.end(started_at, started, completed)
            except Cancelled:
                self.log.line("the collectors stopped: a signal stopped them")
                verdicts = self.r.finish(self.name, started_at, started, completed)
            return EXIT_CODES[str(verdicts["status"])]
        finally:
            for s, h in previous.items():
                signal.signal(s, h)

    def _on_signal(self, signum: int, _frame: Any) -> None:
        """The signal handler of execute. See execute for the three signals."""
        self._signals += 1
        interrupted.set()  # a sweep stops after this run
        if self._signals > 2:  # a forced stop: no wait for a thread or a lock
            os.write(2, b"third signal: ktest stops now\n")
            self.platform.close()  # os._exit skips atexit: stop the SSH masters first (at most about 0.5 s)
            os._exit(128 + signum)
        if self._signals == 1:
            self.log.line(
                "interrupted: the test stops now. Its finally blocks run (send the signal again to stop them)"
            )
        else:
            self.log.line("the finally blocks and the collectors stop now (send the signal again to exit)")
        raise Cancelled("interrupted")  # in the main thread: a running command stops

    @contextlib.contextmanager
    def attached(self) -> Generator[None]:
        """Make this run the run of the test calls (t.check, t.metric...) in this process, while the block runs."""
        _run.attach(self)
        try:
            yield
        finally:
            _run.attach(None)

    def collect(self) -> None:
        """Run the registered collectors and the default collectors. Log each failure, and continue."""
        self.log.write("\n[collecting]\n")
        directory = os.path.join(self.dir, "collect")
        cluster = os.path.join(directory, "cluster")
        os.makedirs(cluster, exist_ok=True)
        cluster_lists = {"nodes.json": "Node", "pods.json": "Pod", "events.json": "Event"}
        for name, kind in cluster_lists.items():
            try:
                items = self.platform.k8s.list("v1", kind, all_namespaces=kind != "Node")
            except ktest_api.Error as e:
                self.log.line(f"collector {name} failed: {e}")
                continue
            write_json(os.path.join(cluster, name), items)
        with self._lock:
            collectors = list(self.collectors)
        slots: dict[str, threading.Semaphore] = {}  # at most 4 collectors at the same time on each node
        threads = []
        for c in collectors:
            slot = slots.setdefault(c.node, threading.Semaphore(4))

            th = threading.Thread(target=self._collect_one, args=(directory, c, slot), daemon=True)
            th.start()
            threads.append(th)
        for th in threads:
            th.join()

    def _collect_one(self, directory: str, c: Collector, slot: threading.Semaphore) -> None:
        """Run one collector on its node, and write its output. Log a failure."""
        with slot:
            try:
                n = self.node(c.node)
            except ktest_api.Error as e:
                self.log.line(f"collector {c.node}/{c.name}: {e}")
                return
            path = os.path.join(directory, c.node, c.name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            try:
                res = n.run(c.cmd, sudo=c.sudo, timeout=300, check=False)
            except Exception as e:
                self.log.line(f"collector {c.node}/{c.name} failed: {e}")
                _write(path + ".error", str(e) + "\n")
                return
            _write(path, res.stdout)
            if res.rc != 0 or res.stderr:
                _write(path + ".stderr", f"rc={res.rc}\n{res.stderr}")

    # --- the methods that the SDK calls ---

    def info(self) -> dict[str, Any]:
        # Copies: a test that changes them must not change the run.
        return copy.deepcopy({"run_id": self.id, "run_dir": self.dir, "scenario": self.name, "params": self.params})

    def error(self, message: str) -> None:
        self.r.error(message)

    def event(self, name: str, node: str | None = None, attrs: dict[str, Any] | None = None) -> None:
        if name == "step.begin":  # an empty line, then the step name with no time
            self.log.write(f"\n[{(attrs or {}).get('step', '')}]\n")
        self.r.event("scenario", name, (node or ""), attrs)

    def check(
        self,
        name: str,
        ok: bool,
        severity: str = "fail",
        node: str | None = None,
        evidence: Any = None,
        compared: dict[str, Any] | None = None,
    ) -> None:
        """Record a check. For a check that does not pass, the log also shows `compared` (the
        expression and the values of its names) and the evidence."""
        severity = severity or "fail"
        if severity not in ("fail", "warn"):
            raise ktest_api.Error("the severity must be fail or warn")
        verdict = self.r.check(name, ok, severity, (node or ""), evidence, compared)
        self.log.line(f"check {verdict}: {name}")
        if verdict != "pass":
            self.log.write("".join(f"{DETAIL}{line}\n" for line in explain_lines(compared, evidence)))

    def write_artifact(self, name: str, content: str) -> str:
        if not is_local(name):
            raise ktest_api.Error("the artifact name must be a relative path in the run directory")
        path = os.path.join(self.dir, "artifacts", os.path.normpath(name))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
        except OSError as e:
            raise ktest_api.Error(f"cannot write {path}: {e.strerror or e}") from None
        return path

    def register_collector(self, node: str, name: str, cmd: str, sudo: bool = True) -> None:
        self.node(node)
        if not is_local(name):
            raise ktest_api.Error("the collector name must be a relative path")
        with self._lock:
            self.collectors.append(Collector(name, node, cmd, sudo))

    def metric(self, name: str, value: float, unit: str | None = None, node: str | None = None) -> None:
        if not name:
            raise ktest_api.Error("a metric must have a name")
        self.r.metric(name, value, (unit or ""), (node or ""))


def _node_json(n: Node) -> dict[str, Any]:
    """A node in run.json."""
    return {
        "name": n.name,
        "address": n.address,
        "inventory_name": n.inventory_name,
        "user": n.user,
        "in_cluster": n.in_cluster,
    }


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


def run_scenario(env: RunEnv, path: str, scenario: Scenario, params: dict[str, Any], opts: Options) -> tuple[int, str]:
    """Run a described test against a loaded environment. Return the exit code and the run directory."""
    r = Run(env, scenario, opts.out, path=path, params=params)
    try:
        r.write_info()
        return r.execute(), r.dir
    finally:
        r.close()


def run(opts: Options) -> int:
    scenario = os.path.abspath(opts.scenario)
    described = describe(scenario)
    params = resolve_params(described, opts.sets)
    env = load_env(opts.site_path)
    with env.platform:
        code, _ = run_scenario(env, scenario, described, params, opts)
    return code
