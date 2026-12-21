"""The `t` object that a test receives. It gives the platform objects (t.node, t.k8s, t.wait,
t.ansible) and the test functions: checks, metrics, artifacts, steps, shell commands, background
tasks and observations."""

import contextlib
import dataclasses
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence, Sized
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, TypeVar, Union

import ktest_api
from ktest_api import CommandFailed, Duration, Expectation, Node, Platform, Result, WaitResult, seconds

from . import _run
from ._explain import explain
from ._run import Cancelled
from .observe import Observation, Observer

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

T = TypeVar("T")

STEP_DURATION_FROM = 10.0  # seconds: a step that takes this long logs its duration at the end
PROGRESS_EVERY = 60.0  # seconds: t.progress logs a line this often

# The data that check(evidence=) and artifact() take: JSON data. Dataclasses (a Pod, an Interface,
# a BootTimeline...) can be at any level in it.
Evidence: TypeAlias = Union[
    None, bool, int, float, str, Sequence["Evidence"], Mapping[str, "Evidence"], "DataclassInstance"
]
Severity: TypeAlias = Literal["fail", "warn"]

log = logging.getLogger("ktest")


def _as_json(value: Evidence) -> Any:
    """Evidence as JSON. A dataclass becomes an object of its fields, without the fields that its repr
    leaves out (for example the platform of a node). Another value becomes a string."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(k): _as_json(v) for k, v in value.items()}
    if isinstance(value, Sequence):
        return [_as_json(v) for v in value]
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _as_json(getattr(value, f.name)) for f in dataclasses.fields(value) if f.repr}
    return str(value)


def _name(node: Node | str | None) -> str | None:
    return node.name if isinstance(node, Node) else node


def _shell(cmd: str, cwd: str, env: dict[str, str], timeout: float, stream: bool) -> Result:
    """Run sh -c cmd in its own process group. Kill the group when the command ends early (a timeout,
    Ctrl-C). With stream, log each line when it arrives.

    Raises ktest_api.Error if the command cannot start or does not end in time."""
    started = time.monotonic()
    try:
        proc = subprocess.Popen(  # noqa: S603 - the command of the test
            ["sh", "-c", cmd],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except OSError as e:
        raise ktest_api.Error(f"local command: {e}") from e
    out: list[str] = []
    err: list[str] = []
    readers = [
        threading.Thread(target=_read_lines, args=(pipe, lines, stream), daemon=True)
        for pipe, lines in ((proc.stdout, out), (proc.stderr, err))
    ]
    try:
        for r in readers:
            r.start()
        proc.wait(timeout)
    except subprocess.TimeoutExpired:
        raise ktest_api.Error(f"local command: no end after {timeout:.0f}s: {cmd}") from None
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        for r in readers:
            r.join(5)
    return Result(proc.returncode, "".join(out), "".join(err), time.monotonic() - started)


def _read_lines(pipe: Iterable[str] | None, lines: list[str], stream: bool) -> None:
    """Read a pipe to its end. Keep each line, and log it if stream is set."""
    for line in pipe or ():
        lines.append(line)
        if stream:
            log.info("shell| %s", line.rstrip("\n"))


class Background:
    """A function that runs in a thread until the test ends or until stop(). ktest calls it as
    fn(stopping). `stopping` is a threading.Event that ktest sets when the function must stop.
    The run records an exception in the function as an error."""

    def __init__(self, name: str, fn: Callable[[threading.Event], object]) -> None:
        self.name = name
        self.stopping = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(fn,), name=name, daemon=True)
        self._thread.start()

    def _run(self, fn: Callable[[threading.Event], object]) -> None:
        try:
            fn(self.stopping)
        except Cancelled:
            pass
        except BaseException as e:
            text = traceback.format_exc()
            _run.run().error(f"background {self.name}: {e}\n{text}")

    def stop(self, timeout: Duration = 30) -> None:
        self.stopping.set()
        self._thread.join(seconds(timeout))


class Test:
    """The object that a test receives as `t`: the objects of the platform (nodes, k8s, wait,
    ansible), and the functions of a test."""

    def __init__(self, info: dict[str, Any], platform: Platform, site_dir: str = "") -> None:
        self.nodes = platform.nodes
        self.k8s = platform.k8s
        self.wait = platform.wait
        self.ansible = platform.ansible
        self.pod_netns = platform.pod_netns  # the network namespace of a pod, on its node
        self._site_dir = site_dir or os.getcwd()
        self.name: str = str(info["scenario"])  # the test name: use it for fixed resource names
        self.run_id: str = str(info["run_id"])  # for the run directory, not for resource names
        self.run_dir: str = str(info["run_dir"])
        self.params: dict[str, Any] = dict(info.get("params") or {})
        self._background: list[Background] = []
        self._observer: Observer | None = None

    def node(self, name: str) -> Node:
        """The node with this name: the Kubernetes name, the inventory name or the SSH address.

        Raises ktest_api.NotFound if no node in the inventory has the name."""
        found = self.nodes.get(name)
        if found is None:
            known = ", ".join(n.name for n in self.nodes)
            raise ktest_api.NotFound(f"no node {name!r} in the inventory (the nodes: {known})")
        return found

    def shell(
        self,
        cmd: str,
        timeout: Duration = 60,
        check: bool = True,
        env: dict[str, str] | None = None,
        cwd: str = "",
        stream: bool = False,
    ) -> Result:
        """Run sh -c cmd on this machine, in the directory cwd. A relative cwd is relative to the
        directory of the site file. Without cwd: the directory of the site file. With stream=True, the
        log also shows each line of the output when it arrives ("shell| <line>").

        Raises ktest_api.Error if cwd is not a directory or the command does not end in time. Raises
        CommandFailed if check=True and the exit code is not 0."""
        directory = os.path.join(self._site_dir, os.path.expanduser(cwd)) if cwd else self._site_dir
        if not os.path.isdir(directory):
            raise ktest_api.Error(f"local command: {directory} is not a directory")
        res = _shell(cmd, directory, {**os.environ, **(env or {})}, seconds(timeout), stream)
        if check and not res.ok:
            raise CommandFailed("local", cmd, res)
        return res

    def log(self, message: object) -> None:
        """Write a line to the log of the run: the terminal and log.txt."""
        log.info(str(message))

    def _event(self, name: str, node: Node | str | None = None, **attrs: Any) -> None:
        _run.run().event(name, _name(node), {k: _as_json(v) for k, v in attrs.items()} or None)

    def check(
        self,
        name: str | Expectation,
        ok: bool | WaitResult | None = None,
        severity: Severity = "fail",
        node: Node | str | None = None,
        evidence: Evidence | Result = None,
    ) -> bool:
        """Record a named assertion. severity="warn" never fails the run. `evidence` is JSON data that
        shows the cause. For a command Result, ktest records its rc, stdout and stderr. For a WaitResult,
        ktest records its time and state. An Expectation (probe.expect_reachable()...) gives its name,
        ok, node and evidence: t.check(probe.expect_reachable()). Returns ok, for use in a condition.

        If the check fails, the log shows the expression of ok, the value of each name in it, and the
        evidence. For example, t.check("x", a == b) shows a and b.

        Raises TypeError if ok is None and name is not an Expectation. Raises ktest_api.Error if
        severity is not "fail" or "warn"."""
        if isinstance(name, Expectation):
            name, ok, node, evidence = name.name, name.ok, name.node, name.evidence
        if ok is None:
            raise TypeError("check needs ok, or an Expectation")
        if isinstance(evidence, Result):
            evidence = {"rc": evidence.rc, "stdout": evidence.stdout.strip(), "stderr": evidence.stderr.strip()}
        elif evidence is None and isinstance(ok, WaitResult):
            evidence = {"elapsed": round(ok.elapsed, 1), "state": ok.state}
        compared = None
        if not ok and (found := explain(sys._getframe(1))):  # noqa: SLF001  # the frame of the caller
            compared = {"expression": found[0], "values": found[1]}
        _run.run().check(name, bool(ok), severity, _name(node), _as_json(evidence), compared)
        return bool(ok)

    def metric(self, name: str, value: float, unit: str = "", node: Node | str | None = None) -> None:
        """Record a number to compare between runs (metrics.json, timeline).

        Raises ktest_api.Error if the name is empty."""
        _run.run().metric(name, float(value), unit or None, _name(node))

    def artifact(self, name: str, content: Evidence) -> str:
        """Write text, JSON data or a dataclass (as JSON) to artifacts/<name> in the run directory.
        Returns the path of the file.

        Raises ktest_api.Error if the name is not a relative path in the run directory, or if the
        write fails."""
        data = _as_json(content)
        text = data if isinstance(data, str) else json.dumps(data, indent=2)
        return _run.run().write_artifact(name, text)

    def collect(self, node: Node | str, name: str, cmd: str, sudo: bool = True) -> None:
        """At the end of the run, run cmd on the node and write its output to collect/<node>/<name> in
        the run directory. The collectors run after the test function ends: after a pass and after a
        failure. The command runs under sudo. sudo=False runs it as the SSH user.

        Raises ktest_api.NotFound if no node has the name. Raises ktest_api.Error if the name is not
        a relative path."""
        _run.run().register_collector(_name(node) or "", name, cmd, sudo)

    def after_new_boot(
        self, name: str, node: "Node | str", action: Callable[[], object], delay: Duration = 0
    ) -> Background:
        """Run action() in the background `delay` seconds after the API reports a new boot of the node.
        Call it before the reboot. The old boot ID comes from the node over SSH, so the node does not
        have to be in the API. If the test ends first, the task stops and does not run the action.
        If the node has no new boot in 30 minutes, the task records an error, and the test fails.

        Raises ktest_api.NotFound if no node in the inventory has the name. Raises the errors of
        Node.boot_id() (for example Unreachable) if the node does not give its boot ID."""
        old_boot = (node if isinstance(node, Node) else self.node(node)).boot_id()
        return self.background(name, lambda stopping: self._after_boot(node, old_boot, action, delay, stopping))

    def _after_boot(
        self,
        node: "Node | str",
        old_boot: str,
        action: Callable[[], object],
        delay: Duration,
        stopping: threading.Event,
    ) -> None:
        """Wait for a new boot of the node, then `delay` seconds, then run action(). Stop if `stopping` is set."""
        if self.wait.new_boot(node, old_boot, interval=1, stopping=stopping) and not stopping.wait(seconds(delay)):
            action()

    def progress(self, items: Iterable[T], what: str) -> Iterator[T]:
        """Give the items of `items` one by one. Each PROGRESS_EVERY seconds, log the number of items
        that are done: "in progress: add the Services (61s): 2 of 25". Use it for a long loop:
        for batch in t.progress(batches, what="add the Services")."""
        total = len(items) if isinstance(items, Sized) else None
        started = reported = time.monotonic()
        for done, item in enumerate(items):
            if time.monotonic() - reported >= PROGRESS_EVERY:
                reported = time.monotonic()
                count = f"{done} of {total}" if total is not None else f"{done} done"
                self.log(f"in progress: {what} ({reported - started:.0f}s): {count}")
            yield item

    def background(self, name: str, fn: Callable[[threading.Event], object]) -> Background:
        """Run fn(stopping) in a thread with the name `name`. ktest sets `stopping` when the test ends
        or when .stop() is called. Give arguments with a lambda:
        t.background("churn", lambda stopping: churn(t, ..., stopping))."""
        bg = Background(name, fn)
        self._background.append(bg)
        return bg

    def stop_background(self) -> None:
        for bg in self._background:
            bg.stop()

    @contextlib.contextmanager
    def observe(
        self,
        nodes: "Node | str | list[Node] | list[str]",
        *samplers: str,
        max_duration: Duration = "6h",
    ) -> Generator[Observation]:
        """Run node samplers (xtables_lock, cni_exec, procs, pressure, kube_proxy) during the block.
        The samplers also start early in each new boot of an observed node, before containerd and
        kubelet, until the block ends or max_duration. A reboot from any source continues the
        observation. Each boot is a segment. The samplers run as root, from /var/lib/ktest/<test name>
        on the node. At the end of the block, ktest pulls the data and removes the files.

        Raises ktest_api.Error if a sampler is unknown, if nodes or samplers are empty, or if the samplers
        do not start on a node."""
        if self._observer is None:
            self._observer = Observer(self)
        targets = nodes if isinstance(nodes, list) else [nodes]
        obs = self._observer.start(
            [n if isinstance(n, Node) else self.node(n) for n in targets], list(samplers), seconds(max_duration)
        )
        try:
            yield obs
        finally:
            obs.stop()

    @contextlib.contextmanager
    def step(self, name: str, node: "Node | str | None" = None) -> Generator[None]:
        """Name a phase of the test in the log and the timeline."""
        self._event("step.begin", node=node, step=name)  # the run log shows the step: [name]
        start = time.monotonic()
        try:
            yield
        finally:
            took = time.monotonic() - start
            if took >= STEP_DURATION_FROM:
                self.log(f"[{name}] took {took:.0f}s")
            self._event("step.end", node=node, step=name, seconds=round(took, 3))
