"""Observation: the samplers of ktest-agent on the nodes (t.observe). This is a ktest extension. It
uses only the public platform calls (node.run, node.pull) and the reboot hooks (Hooks).

The modules:
  __init__.py   Observer (the hooks), Observation and Segment (the results)
  agent.py      the ktest-agent binary, and its copy on a node
  summary.py    the summary of the records of each sampler

If an observed node reboots, the observation continues. Before the reboot, the observer stops the
samplers and pulls their data. Then it arms a unit that starts the samplers early in the next boot.
Each boot gives one segment.
"""

import json
import os
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, override

from ktest_api import Boot, Handle, Hooks, Json, KtestError, Node

from . import agent
from .summary import summarize

if TYPE_CHECKING:
    from .._test import Test

SAMPLERS = ["cni_exec", "kube_proxy", "pressure", "procs", "xtables_lock"]


@dataclass
class Segment:
    """The sampler data of one node for one boot."""

    seq: int
    boot_id: str
    from_boot: bool  # the boot unit started the samplers, before containerd and kubelet
    started: float  # seconds since the boot
    stopped: float
    path: str  # the raw records, relative to the run directory
    summaries: dict[str, Json]
    errors: dict[str, str]


@dataclass
class _Running:
    """The samplers that run now on one node."""
    seq: int
    unit: str
    dir: str  # on the node
    handle: Handle | None  # the undo that stops the unit; None for the boot unit
    boot: bool = False  # the armed boot unit started the samplers


@dataclass
class Observation:
    """The samplers that run on the nodes. See Test.observe."""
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
        """The summary of a sampler for the latest boot of the node. An empty Json if there is none."""
        segments = self.segments.get(node.name if isinstance(node, Node) else node) or []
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
        """The directory of a run on a node: /run/ktest/<run>, on a tmpfs. A reboot removes it."""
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
        """Start the samplers as a transient unit. If ktest stops before the undo, RuntimeMaxSec stops them."""
        path = self._agent(n)
        seq = len(obs.segments.get(n.name, [])) + 1
        unit = f"ktest-agent-{self.t.run_id}-o{obs.id}-s{seq}"
        directory = f"{self.node_dir}/o{obs.id}-s{seq}"
        cmd = (f"systemd-run --quiet --collect --unit={unit} --property=RuntimeMaxSec={int(obs.max_age)} {path} sample "
               f"--out={directory} --samplers={','.join(obs.samplers)}")
        res = n.run(cmd, timeout=30, check=False, undo=f"systemctl stop {unit} 2>/dev/null; true")
        if not res.ok:
            raise KtestError(f"cannot start {unit}: rc={res.rc} {res.stderr.strip()}")
        obs.running[n.name] = _Running(seq, unit, directory, res.handle)

    def _stop_segment(self, obs: Observation, n: Node) -> None:
        """Stop the samplers on a node, pull their data, and make the summaries."""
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
                segment.errors["segment"] = "no data on the node (possibly the node rebooted without the engine)"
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
        """Install a unit that runs the samplers from early in the next boot, before containerd and
        kubelet. The unit runs in one boot only: its first start deletes the arm file. RuntimeMaxSec
        stops it, and the undo removes it.

        Raises KtestError if the unit cannot be installed."""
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
        """Stop the running segments of the node and pull their data. Arm a boot sampler for each."""
        with self._lock:
            paused = [o for o in self.observations if node.name in o.running]
            self.paused[node.name] = paused
        for o in paused:
            self._stop_segment(o, node)
            try:
                self._arm_boot_sampler(o, node)
            except KtestError as e:
                self.t.log(f"observe {o.id}: cannot arm the boot sampler on {node.name} ({e});"
                           " the samplers start again when SSH is available")

    @override
    def after_reboot(self, node: Node, boot: Boot | None) -> None:
        """For each paused observation, use the armed boot sampler, or start a new segment."""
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
                self.t.log(f"observe {o.id} on {node.name}: the boot sampler runs since early in the boot")
                continue
            self.t.log(f"observe {o.id} on {node.name}: the boot sampler did not run; the samplers start now")
            try:
                self._start_segment(o, node)
            except KtestError as e:
                self.t.log(f"observe {o.id} on {node.name}: {e}")


def _read(segment: Segment, directory: str, samplers: list[str]) -> None:
    """Read the metadata, the errors and the summary of each sampler from the pulled directory."""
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
