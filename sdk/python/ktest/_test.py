"""The `t` object that a scenario receives. It gives the platform objects (t.node, t.k8s, t.wait)
and the test functions: checks, metrics, artifacts, steps, background tasks and observations."""

import contextlib
import json
import threading
import time
import traceback
from collections.abc import Callable, Generator, Iterable, Iterator, Sized
from typing import TypeVar

from ._api import (PROGRESS_EVERY, STEP_DURATION_FROM, Ansible, Duration, Evidence, Hooks, K8s, Node, Nodes, Result,
                   Severity, Wait, WaitResult, _as_json, _optional_name, _plain_map, seconds, shell)
from ._engine import Cancelled, call, engine
from ._json import Json, JSONInput
from .observe import Observation, Observer

T = TypeVar("T")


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
            call(engine().error, message=f"background {self.name}: {e}\n{text}")

    def stop(self, timeout: Duration = 30) -> None:
        self.stopping.set()
        self._thread.join(seconds(timeout))


class Test:
    """The handle a scenario receives as `t`."""

    def __init__(self, info: Json) -> None:
        self.run_id: str = info.str("run_id")
        self.run_label: str = info.str("run_label")  # value of the ktest.io/run label on objects this run created
        self.run_dir: str = info.str("run_dir")
        self.params: Json = info.obj("params")
        self.nodes = Nodes(self)
        self.k8s = K8s()
        self.ansible = Ansible()
        self.wait = Wait(self)
        self._background: list[Background] = []
        self.hooks: list[Hooks] = []  # extensions add their Hooks here (see Hooks)
        self._observer: Observer | None = None

    def node(self, name: str) -> Node:
        return self.nodes.get(name)

    def log(self, message: object) -> None:
        call(engine().log_line, message=str(message))

    def _event(self, name: str, node: "Node | str | None" = None, **attrs: JSONInput) -> None:
        call(engine().event, name=name, node=_optional_name(node), attrs=_plain_map(attrs) if attrs else None)

    def check(self,
              name: str,
              ok: bool | WaitResult,
              severity: Severity = "fail",
              node: "Node | str | None" = None,
              evidence: "Evidence | Result" = None) -> bool:
        """Record a named assertion. severity="warn" never fails the run. `evidence` is anything JSON-like
        that shows why; a command Result is recorded as its rc, stdout and stderr.
        Returns ok, so it can be used in conditions."""
        if isinstance(evidence, Result):
            evidence = {"rc": evidence.rc, "stdout": evidence.stdout.strip(), "stderr": evidence.stderr.strip()}
        else:
            evidence = _as_json(evidence)
        call(engine().check, name=name, ok=bool(ok), severity=severity, node=_optional_name(node), evidence=evidence)
        return bool(ok)

    def shell(self, cmd: str, timeout: Duration = 60, check: bool = True, env: dict[str, str] | None = None) -> Result:
        """Run sh -c cmd on this machine (see ktest.shell)."""
        return shell(cmd, timeout=timeout, check=check, env=env)

    def metric(self, name: str, value: float, unit: str = "", node: "Node | str | None" = None) -> None:
        """Record a number for comparing runs (metrics.json, timeline)."""
        call(engine().metric, name=name, value=float(value), unit=unit or None, node=_optional_name(node))

    def artifact(self, name: str, content: "Evidence") -> str:
        """Save text, JSON data or a dataclass (as JSON) to artifacts/<name> in the run dir."""
        data = _as_json(content)
        text = data if isinstance(data, str) else json.dumps(data, indent=2)
        return call(engine().write_artifact, name=name, content=text)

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
        self.log(f"[{name}]")
        self._event("step.begin", node=node, step=name)
        start = time.monotonic()
        try:
            yield
        finally:
            took = time.monotonic() - start
            if took >= STEP_DURATION_FROM:
                self.log(f"[{name}] took {took:.0f}s")
            self._event("step.end", node=node, step=name, seconds=round(took, 3))
