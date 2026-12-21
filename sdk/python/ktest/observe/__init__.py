"""Observation: the samplers of ktest-agent on the nodes (t.observe). This is a ktest extension. It
uses only the public platform calls (node.run, node.pull).

The modules:
  __init__.py   Observer, Observation and Segment (the results)
  agent.py      the ktest-agent binary, and its copy on a node
  summary.py    the summary of the records of each sampler, and its typed class

An observation is a systemd unit on each node:

1. Start: the first observation of a test removes the leftovers of an earlier run. Then the unit
   starts the samplers.
2. Each boot: the unit starts the samplers early in the boot, before containerd and kubelet. Thus a
   reboot from any source (the test, an Ansible play, a crash) continues the observation.
3. The samplers write one directory for each boot ID, on disk:
   /var/lib/ktest/<test name>/o<id>/<boot id>/.
4. Deadline: max_duration after the start, by the clock of the node. The samplers stop at the
   deadline in each boot. The unit does not start them after it.
5. Stop: obs.stop() disables the unit, pulls the directories, and removes the files. Each boot
   gives one segment.
"""

import json
import os
import shlex
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, overload

import ktest_api
from ktest_api import Node

from . import agent
from .summary import (
    CniExecSummary,
    KubeProxySummary,
    LockSummary,
    PressureSummary,
    ProcsSummary,
    Summaries,
    summarize,
)

if TYPE_CHECKING:
    from .._test import Test

SAMPLERS = ["cni_exec", "kube_proxy", "pressure", "procs", "xtables_lock"]
NODE_ROOT = "/var/lib/ktest"  # on disk: the data survives a reboot
MAX_FILE_MB = 256  # the maximum size of each sampler file, for each boot


@dataclass
class Segment:
    """The sampler data of one node for one boot."""

    seq: int
    boot_id: str
    from_boot: bool  # the boot unit started the samplers early in the boot, before containerd and kubelet
    started: float  # seconds since the boot
    stopped: float
    path: str  # the raw records, relative to the run directory
    summaries: Summaries  # the summary of each sampler, for example summaries.xtables_lock
    errors: dict[str, str]


@dataclass
class _Running:
    """The unit of an observation on one node."""

    unit: str
    dir: str  # the data on the node: one directory for each boot ID
    first_boot: str  # the boot ID when the observation started


@dataclass
class Observation:
    """The samplers that run on the nodes. See Test.observe."""

    id: int
    samplers: list[str]
    max_duration: float
    observer: "Observer"
    segments: dict[str, list[Segment]] = field(default_factory=dict)
    running: dict[str, _Running] = field(default_factory=dict)
    stopped: bool = False

    def stop(self) -> None:
        if not self.stopped:
            self.stopped = True
            self.observer.stop(self)

    @overload
    def summary(self, sampler: Literal["xtables_lock"], node: "Node | str") -> LockSummary: ...
    @overload
    def summary(self, sampler: Literal["cni_exec"], node: "Node | str") -> CniExecSummary: ...
    @overload
    def summary(self, sampler: Literal["procs"], node: "Node | str") -> ProcsSummary: ...
    @overload
    def summary(self, sampler: Literal["pressure"], node: "Node | str") -> PressureSummary: ...
    @overload
    def summary(self, sampler: Literal["kube_proxy"], node: "Node | str") -> KubeProxySummary: ...
    def summary(
        self, sampler: str, node: "Node | str"
    ) -> LockSummary | CniExecSummary | ProcsSummary | PressureSummary | KubeProxySummary:
        """The summary of a sampler for the latest boot of the node. If there is no data, the summary
        is empty: records is 0 and window is None.

        Raises ktest_api.Error if the sampler is not known."""
        segments = self.segments.get(node.name if isinstance(node, Node) else node) or []
        s = segments[-1].summaries if segments else Summaries.from_raw({})
        by_sampler = {
            "xtables_lock": s.xtables_lock,
            "cni_exec": s.cni_exec,
            "procs": s.procs,
            "pressure": s.pressure,
            "kube_proxy": s.kube_proxy,
        }
        found = by_sampler.get(sampler)
        if found is None:
            raise ktest_api.Error(f'unknown sampler "{sampler}" (known: {", ".join(SAMPLERS)})')
        return found


class Observer:
    """The observations of one test."""

    def __init__(self, t: "Test") -> None:
        self.t = t
        self.observations: list[Observation] = []
        self.cleaned: set[str] = set()  # the nodes where this test removed the leftovers of an earlier run
        self._lock = threading.Lock()

    @property
    def node_dir(self) -> str:
        """The directory of the test on a node. The name comes from the test name: the next run finds
        the leftovers."""
        return f"{NODE_ROOT}/{self.t.name}"

    def _unit(self, obs: Observation) -> str:
        return f"ktest-agent-{self.t.name}-o{obs.id}.service"

    def start(self, nodes: list[Node], samplers: list[str], max_duration: float) -> Observation:
        for s in samplers:
            if s not in SAMPLERS:
                raise ktest_api.Error(f'unknown sampler "{s}" (known: {", ".join(SAMPLERS)})')
        if not samplers or not nodes:
            raise ktest_api.Error("observe needs nodes and samplers")
        with self._lock:
            obs = Observation(len(self.observations) + 1, samplers, max_duration, self)
            self.observations.append(obs)
        for n in nodes:
            try:
                self._start(obs, n)
            except ktest_api.Error as e:
                raise ktest_api.Error(f"observe on {n.name}: {e}") from None
        return obs

    def stop(self, obs: Observation) -> None:
        for name in list(obs.running):
            self._stop(obs, self.t.node(name))

    def _remove_leftovers(self, n: Node) -> None:
        """Remove the units and the files of an earlier run of this test (one time for each node)."""
        with self._lock:
            if n.name in self.cleaned:
                return
            self.cleaned.add(n.name)
        units = f"/etc/systemd/system/ktest-agent-{self.t.name}-o*.service"
        n.run(
            f"""for f in {units}; do
  [ -e "$f" ] || continue
  systemctl disable --quiet --now "$(basename "$f")" 2>/dev/null
  rm -f "$f"
done
systemctl daemon-reload
rm -rf {self.node_dir}""",
            timeout=120,
            sudo=True,
        )

    def _start(self, obs: Observation, n: Node) -> None:
        """Install and start the unit of the observation on the node.

        Raises ktest_api.Error if the unit does not start."""
        self._remove_leftovers(n)
        path = agent.install(n, self.node_dir, self.t.log)
        unit = self._unit(obs)
        data = f"{self.node_dir}/o{obs.id}"
        script = f"{self.node_dir}/o{obs.id}.sh"
        samplers = ",".join(obs.samplers)
        body = f"""[Unit]
Description=ktest samplers: test {self.t.name}, observation {obs.id}
DefaultDependencies=no
After=local-fs.target
Before=containerd.service kubelet.service

[Service]
ExecStart=/bin/sh {script}

[Install]
WantedBy=sysinit.target
"""
        install = f"""set -e
deadline=$(( $(date +%s) + {int(obs.max_duration)} ))
mkdir -p {data}
cat > {script} <<EOF
# The unit starts the samplers in each boot. The samplers stop at the deadline.
[ "\\$(date +%s)" -lt $deadline ] || exit 0
exec {path} sample --out={data}/\\$(cat /proc/sys/kernel/random/boot_id) --samplers={samplers} \\
  --max-file-mb={MAX_FILE_MB} --until=$deadline
EOF
cat > /etc/systemd/system/{unit}
systemctl daemon-reload
systemctl enable --quiet --now {unit}
cat /proc/sys/kernel/random/boot_id"""
        res = n.run(install, timeout=60, stdin=body, check=False, sudo=True)
        if not res.ok:
            raise ktest_api.Error(f"cannot start {unit}: rc={res.rc} {res.stderr.strip()}")
        obs.running[n.name] = _Running(unit, data, res.stdout.strip())

    def _stop(self, obs: Observation, n: Node) -> None:
        """Stop the unit on the node, pull the data of each boot, and remove the unit and the data.
        Make one segment for each boot."""
        s = obs.running.pop(n.name)
        local = os.path.join(self.t.run_dir, "series", n.name, f"o{obs.id}")
        try:
            n.run(
                f"systemctl disable --quiet --now {s.unit} 2>/dev/null; rm -f /etc/systemd/system/{s.unit};"
                " systemctl daemon-reload",
                timeout=60,
                sudo=True,
            )
            if n.run(f"test -d {s.dir}", timeout=30, check=False, sudo=True).ok:
                n.pull(s.dir, local)
            others = any(n.name in o.running for o in self.observations)
            remove = f"rm -rf {shlex.quote(s.dir)}"
            if not others:  # the last observation of the test on the node removes all its files
                remove = f"rm -rf {shlex.quote(self.node_dir)}; rmdir {NODE_ROOT} 2>/dev/null || true"
            n.run(remove, timeout=60, sudo=True)
        except ktest_api.Error as e:
            self.t.log(f"observe {obs.id} on {n.name}: the data is lost: {e}")
            obs.segments.setdefault(n.name, []).append(
                Segment(
                    1,
                    "",
                    False,
                    0.0,
                    0.0,
                    os.path.relpath(local, self.t.run_dir),
                    Summaries.from_raw({}),
                    {"segment": str(e)},
                )
            )
            return
        boots = os.listdir(local) if os.path.isdir(local) else []
        boots.sort(key=lambda b: _started_ts(os.path.join(local, b)))
        if not boots:
            self.t.log(f"observe {obs.id} on {n.name}: no data on the node")
        for seq, boot in enumerate(boots, start=1):
            directory = os.path.join(local, boot)
            segment = Segment(
                seq,
                boot,
                boot != s.first_boot,
                0.0,
                0.0,
                os.path.relpath(directory, self.t.run_dir),
                Summaries.from_raw({}),
                {},
            )
            _read(segment, directory, obs.samplers)
            obs.segments.setdefault(n.name, []).append(segment)


def _started_ts(directory: str) -> float:
    """The wall time at which the samplers started in a boot directory (0 if unknown)."""
    try:
        with open(os.path.join(directory, "meta.json"), encoding="utf-8") as f:
            return float((json.load(f) or {}).get("started_ts") or 0)
    except (OSError, ValueError, TypeError):
        return 0.0


def _read(segment: Segment, directory: str, samplers: list[str]) -> None:
    """Read the metadata, the errors and the summary of each sampler from the pulled directory."""
    meta: dict[str, Any] = {}
    try:
        with open(os.path.join(directory, "meta.json"), encoding="utf-8") as f:
            meta = json.load(f) or {}
    except (OSError, ValueError):
        pass
    segment.boot_id = str(meta.get("boot_id") or segment.boot_id)
    for s in meta.get("full") or []:
        segment.errors[str(s)] = f"the file has its maximum size ({MAX_FILE_MB} MiB): later records are lost"
    segment.started = float(meta.get("started") or 0)
    segment.stopped = float(meta.get("stopped") or 0)
    raw: dict[str, dict[str, Any]] = {}
    for s in samplers:
        try:
            with open(os.path.join(directory, s + ".error"), encoding="utf-8", errors="replace") as f:
                segment.errors[s] = f.read().strip()
        except OSError:
            pass
        try:
            with open(os.path.join(directory, s + ".jsonl"), "rb") as f:
                raw[s] = summarize(s, f.read())
        except OSError:
            continue
    segment.summaries = Summaries.from_raw(raw)
