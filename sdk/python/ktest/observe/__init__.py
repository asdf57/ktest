"""Observation: the samplers of ktest-agent on the nodes (t.observe). This is a ktest extension. It
uses only the public platform calls (node.run, node.pull) and the reboot hooks (Hooks).

The modules:
  __init__.py   Observer (the hooks), Observation and Segment (the results)
  agent.py      the ktest-agent binary, and its copy on a node
  summary.py    the summary of the records of each sampler

A reboot of an observed node continues the observation. Before the reboot, the observer stops the
samplers, pulls their data, and arms a unit that starts the samplers early in the next boot. Each
boot gives one segment.
"""

import json
import os
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, override

from .._api import Boot, Handle, Hooks, Node, _name
from .._engine import KtestError
from .._json import Json
from . import agent
from .summary import summarize

if TYPE_CHECKING:
    from .._test import Test

SAMPLERS = ["cni_exec", "kube_proxy", "pressure", "procs", "xtables_lock"]


@dataclass
class Segment:
    """One node's sampler data for one boot."""

    seq: int
    boot_id: str
    from_boot: bool  # started by the one-boot sampler, before containerd/kubelet
    started: float  # seconds since boot
    stopped: float
    path: str  # raw series, relative to the run dir
    summaries: dict[str, Json]
    errors: dict[str, str]


@dataclass
class _Running:
    """The samplers that run now on one node."""
    seq: int
    unit: str
    dir: str  # on the node
    handle: Handle | None  # the undo that stops the unit; None for the boot unit
    boot: bool = False  # started by the armed boot unit


@dataclass
class Observation:
    """Samplers running on nodes; see Test.observe."""
    id: int
    samplers: list[str]
    max_age: float
    observer: "Observer"
    segments: dict[str, list[Segment]] = field(default_factory=dict)
    running: dict[str, _Running] = field(default_factory=dict)
    stopped: bool = False

    def stop(self) -> None:
        if not self.stopped:
            self.stopped = True
            self.observer.stop(self)

    def summary(self, sampler: str, node: "Node | str") -> Json:
        """A sampler's summary for the node's latest boot."""
        segments = self.segments.get(_name(node)) or []
        if not segments:
            return Json()
        return segments[-1].summaries.get(sampler) or Json()


class Observer(Hooks):
    """The observations of one test."""

    def __init__(self, t: "Test") -> None:
        self.t = t
        self.observations: list[Observation] = []
        self.paused: dict[str, list[Observation]] = {}  # node name: the observations during its reboot
        self.agent_undo: set[str] = set()  # the nodes that have an undo for the agent
        self._lock = threading.Lock()

    @property
    def node_dir(self) -> str:
        """Everything of a run on a node: /run/ktest/<run>, a tmpfs (gone after a reboot)."""
        return "/run/ktest/" + self.t.run_id

    @property
    def boot_dir(self) -> str:
        return "/var/lib/ktest/" + self.t.run_id

    def start(self, nodes: list[Node], samplers: list[str], max_age: float) -> Observation:
        for s in samplers:
            if s not in SAMPLERS:
                raise KtestError(f'unknown sampler "{s}" (known: {", ".join(SAMPLERS)})')
        if not samplers or not nodes:
            raise KtestError("observe needs nodes and samplers")
        with self._lock:
            obs = Observation(len(self.observations) + 1, samplers, max_age, self)
            self.observations.append(obs)
        for n in nodes:
            try:
                self._start_segment(obs, n)
            except KtestError as e:
                raise KtestError(f"observe on {n.name}: {e}") from None
        return obs

    def stop(self, obs: Observation) -> None:
        for name in list(obs.running):
            self._stop_segment(obs, self.t.node(name))

    def _agent(self, n: Node) -> str:
        with self._lock:
            undo = n.name not in self.agent_undo
            self.agent_undo.add(n.name)
        return agent.install(n, self.node_dir, undo, self.t.log)

    def _start_segment(self, obs: Observation, n: Node) -> None:
        """The samplers as a transient unit. RuntimeMaxSec stops them if ktest stops without cleanup."""
        path = self._agent(n)
        seq = len(obs.segments.get(n.name, [])) + 1
        unit = f"ktest-agent-{self.t.run_id}-o{obs.id}-s{seq}"
        directory = f"{self.node_dir}/o{obs.id}-s{seq}"
        cmd = (f"systemd-run --quiet --collect --unit={unit} --property=RuntimeMaxSec={int(obs.max_age)} {path} sample "
               f"--out={directory} --samplers={','.join(obs.samplers)}")
        res = n.run(cmd, timeout=30, check=False, undo=f"systemctl stop {unit} 2>/dev/null; true")
        if not res.ok:
            raise KtestError(f"starting {unit}: rc={res.rc} {res.stderr.strip()}")
        obs.running[n.name] = _Running(seq, unit, directory, res.handle)

    def _stop_segment(self, obs: Observation, n: Node) -> None:
        """Stop the samplers on a node, pull their data and summarize it."""
        s = obs.running.pop(n.name)
        local = os.path.join("series", n.name, f"o{obs.id}-s{s.seq}")
        segment = Segment(s.seq, "", s.boot, 0.0, 0.0, local, {}, {})
        try:
            res = n.run(f"systemctl stop {s.unit} 2>/dev/null; test -d {s.dir}", timeout=30, check=False)
            if res.ok:
                if s.handle is not None:
                    s.handle.release()
                n.pull(s.dir, os.path.join(self.t.run_dir, local))
                n.run(f"rm -rf {s.dir}", timeout=60, check=False)
            else:
                segment.errors["segment"] = "no data on the node (it rebooted without the engine knowing?)"
        except KtestError as e:
            segment.errors["segment"] = str(e)
        if "segment" in segment.errors:
            self.t.log(f"observe {obs.id} on {n.name}: segment {s.seq} lost: {segment.errors['segment']}")
        else:
            _read(segment, os.path.join(self.t.run_dir, local), obs.samplers)
        obs.segments.setdefault(n.name, []).append(segment)

    def _boot_unit(self, obs: Observation) -> str:
        return f"ktest-boot-{self.t.run_id}-o{obs.id}.service"

    def _arm_boot_sampler(self, obs: Observation, n: Node) -> None:
        """A unit that runs the samplers from early in the next boot, before containerd and kubelet,
        for one boot only (an arm file its first start deletes; RuntimeMaxSec; the undo removes it)."""
        self._agent(n)
        unit = self._boot_unit(obs)
        directory = self.boot_dir
        unit_file = "/etc/systemd/system/" + unit
        cleanup = (f"systemctl disable --now {unit} 2>/dev/null; rm -f {unit_file}; rm -rf {directory};"
                   " systemctl daemon-reload; true")
        body = f"""[Unit]
Description=ktest boot sampler for run {self.t.run_id} (one boot only)
DefaultDependencies=no
After=local-fs.target
Before=containerd.service kubelet.service
ConditionPathExists={directory}/arm

[Service]
ExecStartPre=/bin/rm -f {directory}/arm
ExecStart={directory}/ktest-agent sample --out={self.node_dir}/boot-o{obs.id} --samplers={','.join(obs.samplers)}
RuntimeMaxSec={int(obs.max_age)}

[Install]
WantedBy=sysinit.target
"""
        script = f"""set -e
mkdir -p {directory}
chmod 700 {directory}
cp {self.node_dir}/ktest-agent {directory}/ktest-agent
cat > {unit_file}
touch {directory}/arm
systemctl daemon-reload
systemctl enable --quiet {unit}"""
        res = n.run(script, timeout=60, stdin=body, check=False, undo=cleanup)
        if not res.ok:
            raise KtestError(f"rc={res.rc} {res.stderr.strip()}")

    @override
    def before_reboot(self, node: Node) -> None:
        """Stop and pull the running segments of the node, and arm a boot sampler for each."""
        with self._lock:
            paused = [o for o in self.observations if node.name in o.running]
            self.paused[node.name] = paused
        for o in paused:
            self._stop_segment(o, node)
            try:
                self._arm_boot_sampler(o, node)
            except KtestError as e:
                self.t.log(f"observe {o.id}: arming the boot sampler on {node.name} failed ({e});"
                           " the samplers start again when SSH is back")

    @override
    def after_reboot(self, node: Node, boot: Boot | None) -> None:
        """Adopt the armed boot sampler of each paused observation, or start a new segment."""
        with self._lock:
            paused = self.paused.pop(node.name, [])
        for o in paused:
            seq = len(o.segments.get(node.name, [])) + 1
            unit = self._boot_unit(o)
            try:
                active = node.run("systemctl is-active " + unit, timeout=30, check=False).stdout.strip() == "active"
            except KtestError:
                active = False
            if active:
                o.running[node.name] = _Running(seq, unit, f"{self.node_dir}/boot-o{o.id}", None, True)
                self.t.log(f"observe {o.id} on {node.name}: boot sampler running since early boot")
                continue
            self.t.log(f"observe {o.id} on {node.name}: boot sampler did not run; starting samplers now")
            try:
                self._start_segment(o, node)
            except KtestError as e:
                self.t.log(f"observe {o.id} on {node.name}: {e}")


def _read(segment: Segment, directory: str, samplers: list[str]) -> None:
    """Read the meta data, the errors and the summary of each sampler from the pulled directory."""
    meta: dict[str, Any] = {}
    try:
        with open(os.path.join(directory, "meta.json"), encoding="utf-8") as f:
            meta = json.load(f) or {}
    except (OSError, ValueError):
        pass
    segment.boot_id = str(meta.get("boot_id") or "")
    segment.started = float(meta.get("started") or 0)
    segment.stopped = float(meta.get("stopped") or 0)
    for s in samplers:
        try:
            with open(os.path.join(directory, s + ".error"), encoding="utf-8", errors="replace") as f:
                segment.errors[s] = f.read().strip()
        except OSError:
            pass
        try:
            with open(os.path.join(directory, s + ".jsonl"), "rb") as f:
                segment.summaries[s] = Json(summarize(s, f.read()))
        except OSError:
            continue
