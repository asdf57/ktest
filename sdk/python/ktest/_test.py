"""The `t` object that a scenario receives. It gives the platform objects (t.node, t.k8s, t.wait)
and the test functions: checks, metrics, artifacts, steps, background tasks and observations."""

import contextlib
import dataclasses
import json
import sys
import threading
import time
import traceback
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence, Sized
from typing import TYPE_CHECKING, Literal, TypeAlias, TypeVar, Union

from ktest_api import Cancelled, Duration, Expectation, JSONInput, JSONValue, Json, Node, Platform, Result, WaitResult
from ktest_api import seconds
from ktest_api._api import PROGRESS_EVERY
from ktest_api._current import call
from ktest_api._json import loads, plain

from . import _run
from ._explain import explain
from .observe import Observation, Observer

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

T = TypeVar("T")

STEP_DURATION_FROM = 10.0  # seconds: a step that takes this long logs its duration at the end

# What check(evidence=) and artifact() take: JSON-shaped data, with dataclasses (a Pod, an Interface,
# a BootTimeline...) anywhere in it.
Evidence: TypeAlias = Union[None, bool, int, float, str, Sequence["Evidence"], Mapping[str, "Evidence"],
                            "DataclassInstance"]
Severity: TypeAlias = Literal["fail", "warn"]


def _as_json(value: Evidence) -> JSONValue:
    """Evidence as JSON. A field of a dataclass that is not JSON becomes a string."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(k): _as_json(v) for k, v in value.items()}
    if isinstance(value, Sequence):
        return [_as_json(v) for v in value]
    return loads(json.dumps(dataclasses.asdict(value), default=str))


def _name(node: Node | str | None) -> str | None:
    return node.name if isinstance(node, Node) else node


class Background:
    """A function running in a thread for the rest of the scenario (or until
    stop()). It is called as fn(stopping), with a threading.Event set when it should stop.
    An exception in it is recorded as a run error."""

    def __init__(self, name: str, fn: Callable[[threading.Event], object]) -> None:
        self.name = name
        self.stopping = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(fn, ), name=name, daemon=True)
        self._thread.start()

    def _run(self, fn: Callable[[threading.Event], object]) -> None:
        try:
            fn(self.stopping)
        except Cancelled:
            pass
        except BaseException as e:
            text = traceback.format_exc()
            call(_run.run().error, message=f"background {self.name}: {e}\n{text}")

    def stop(self, timeout: Duration = 30) -> None:
        self.stopping.set()
        self._thread.join(seconds(timeout))


class Test(Platform):
    """The handle a scenario receives as `t`: the platform (ktest_api.Platform: nodes, k8s, wait,
    ansible), and the functions of a test."""

    def __init__(self, info: Json) -> None:
        super().__init__()
        self.run_id: str = info.str("run_id")
        self.run_label: str = info.str("run_label")  # value of the ktest.io/run label on objects this run created
        self.run_dir: str = info.str("run_dir")
        self.params: Json = info.obj("params")
        self._background: list[Background] = []
        self._observer: Observer | None = None

    def _event(self, name: str, node: Node | str | None = None, **attrs: JSONInput) -> None:
        call(_run.run().event, name=name, node=_name(node), attrs={k: plain(v) for k, v in attrs.items()} or None)

    def check(self,
              name: str | Expectation,
              ok: bool | WaitResult | None = None,
              severity: Severity = "fail",
              node: Node | str | None = None,
              evidence: Evidence | Result = None) -> bool:
        """Record a named assertion. severity="warn" never fails the run. `evidence` is anything JSON-like
        that shows why; a command Result is recorded as its rc, stdout and stderr, and a WaitResult
        gives its time and state. An Expectation (probe.expect_reachable()...) gives its name, ok,
        node and evidence: t.check(probe.expect_reachable()). Returns ok, so it can be used in conditions.

        If the check fails, the log shows the expression of ok and the value of each name in it
        (t.check("x", a == b) shows a and b), and the evidence."""
        if isinstance(name, Expectation):
            name, ok, node, evidence = name.name, name.ok, name.node, name.evidence
        if ok is None:
            raise TypeError("check needs ok, or an Expectation")
        if isinstance(evidence, Result):
            evidence = {"rc": evidence.rc, "stdout": evidence.stdout.strip(), "stderr": evidence.stderr.strip()}
        elif evidence is None and isinstance(ok, WaitResult):
            evidence = {"elapsed": round(ok.elapsed, 1), "state": ok.state}
        compared = None
        if not ok and (found := explain(sys._getframe(1))):  # pylint: disable=protected-access
            compared = {"expression": found[0], "values": found[1]}
        call(_run.run().check,
             name=name,
             ok=bool(ok),
             severity=severity,
             node=_name(node),
             evidence=_as_json(evidence),
             compared=compared)
        return bool(ok)

    def metric(self, name: str, value: float, unit: str = "", node: Node | str | None = None) -> None:
        """Record a number for comparing runs (metrics.json, timeline)."""
        call(_run.run().metric, name=name, value=float(value), unit=unit or None, node=_name(node))

    def artifact(self, name: str, content: Evidence) -> str:
        """Save text, JSON data or a dataclass (as JSON) to artifacts/<name> in the run dir."""
        data = _as_json(content)
        text = data if isinstance(data, str) else json.dumps(data, indent=2)
        return call(_run.run().write_artifact, name=name, content=text)

    def collect(self, node: Node | str, name: str, cmd: str, sudo: bool = True) -> None:
        """At the end of the run, save the output of cmd on the node to collect/<node>/<name> in the
        run dir. The collectors run before the undo."""
        call(_run.run().register_collector,
             node=node.name if isinstance(node, Node) else node,
             name=name,
             cmd=cmd,
             sudo=sudo)

    def after_new_boot(self,
                       name: str,
                       node: "Node | str",
                       action: Callable[[], object],
                       delay: Duration = 0) -> Background:
        """Run action() in the background `delay` seconds after the API reports a new boot of the node.
        Call it before the reboot. The task stops without the action if the scenario ends first."""
        old_boot = self.k8s.boot_id(node)

        def run(stopping: threading.Event) -> None:
            if self.wait.new_boot(node, old_boot, interval=1, stopping=stopping) and not stopping.wait(seconds(delay)):
                action()

        return self.background(name, run)

    def progress(self, items: Iterable[T], what: str) -> Iterator[T]:
        """Give the items of `items` one by one. Each PROGRESS_EVERY seconds, log how many items are
        done: "in progress: add the Services (61s): 2 of 25". Use it for a long loop:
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
        """Run fn(stopping) in a thread named `name`; `stopping` is set when the scenario ends (or on
        .stop()). Pass arguments with a lambda: t.background("churn", lambda stopping: churn(t, ..., stopping))."""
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
        """Run node samplers (xtables_lock, cni_exec, procs, pressure, kube_proxy) for
        the block. A reboot of an observed node continues the observation in the
        new boot from before containerd/kubelet start; each boot is a segment."""
        if self._observer is None:
            self._observer = Observer(self)
            self.hooks.append(self._observer)
        targets = nodes if isinstance(nodes, list) else [nodes]
        obs = self._observer.start([n if isinstance(n, Node) else self.node(n) for n in targets], list(samplers),
                                   seconds(max_duration))
        try:
            yield obs
        finally:
            obs.stop()

    @contextlib.contextmanager
    def step(self, name: str, node: "Node | str | None" = None) -> Generator[None]:
        """Name a phase of the scenario in the log and timeline."""
        self._event("step.begin", node=node, step=name)  # the run log shows the step: [name]
        start = time.monotonic()
        try:
            yield
        finally:
            took = time.monotonic() - start
            if took >= STEP_DURATION_FROM:
                self.log(f"[{name}] took {took:.0f}s")
            self._event("step.end", node=node, step=name, seconds=round(took, 3))
