"""The `t` object a scenario receives. Every method is one engine call (or a few
plain commands over SSH); the engine does the work, journals undo for every
change, and cleans up on any exit, so scenarios never write cleanup code."""

import abc
import base64
import builtins
import concurrent.futures
import contextlib
import copy
import dataclasses
import hashlib
import datetime
import json
import math
import os
import re
import shlex
import threading
import time
import traceback
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence, Sized
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, TypeAlias, TypeVar, Union, overload, override

from ._json import JSON, Json, JSONError, JSONInput, JSONValue, get_dict, get_list, loads, plain
from ._engine import Cancelled, KtestError, call, engine
from .net import Endpoint, pod_netns_command

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

    from .engine.site import Node as SiteNode

T = TypeVar("T")

Duration: TypeAlias = str | int | float
# What check(evidence=) and artifact() take: JSON-shaped data, with dataclasses (a Pod, an Interface,
# a BootTimeline...) anywhere in it.
Evidence: TypeAlias = Union[None, bool, int, float, str, Sequence["Evidence"], Mapping[str, "Evidence"],
                            "DataclassInstance"]
Severity: TypeAlias = Literal["fail", "warn"]
OnTimeout: TypeAlias = Literal["raise", "return"]

_DURATION = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")
_UNIT_SECONDS = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}


def seconds(value: Duration) -> float:
    """A duration param ("1h30m", "90s", "250ms", or a number of seconds) in seconds."""
    if isinstance(value, (int, float)):
        return float(value)
    text = value.strip()
    try:
        return float(text)
    except ValueError:
        pass
    parts = _DURATION.findall(text)
    if not parts or "".join(n + u for n, u in parts) != text:
        raise ValueError(f"not a duration: {value!r}")
    return sum(float(n) * _UNIT_SECONDS[u] for n, u in parts)


def _name(node: "Node | str") -> str:
    if isinstance(node, str):
        return node
    return node.name


def _optional_name(node: "Node | str | None") -> str | None:
    if not node:
        return None
    return _name(node)


class CommandFailed(Exception):
    """A node command exited non-zero and check=True."""

    def __init__(self, node: str, cmd: str, result: "Result") -> None:
        super().__init__(f"{node}: `{cmd}` exited {result.rc}: {result.stderr.strip()[:500]}")
        self.result = result


class WaitTimeout(TimeoutError):
    """A wait ran out of time; .result.state holds what was last observed."""

    def __init__(self, what: str, result: "WaitResult") -> None:
        super().__init__(
            f"{what} not reached after {result.elapsed:.0f}s; last state: {json.dumps(result.state)[:1000]}")
        self.result = result


PROGRESS_EVERY = 60.0  # seconds between the "still waiting" lines of a wait
STEP_DURATION_FROM = 10.0  # seconds: a step that takes this long logs its duration at the end


def progress_line(what: str, elapsed: float, timeout: float, status: object = None) -> str:
    line = f"still waiting: {what} ({elapsed:.0f}s of {timeout:.0f}s)"
    return f"{line}: {status}" if status is not None else line


@dataclass(frozen=True)
class Process:
    pid: int
    ppid: int
    age: float  # seconds since it started
    comm: str


class Handle:
    """A change with a journalled undo. undo() reverts it now instead of at cleanup."""

    def __init__(self, undo_ids: list[int]) -> None:
        self.undo_ids: list[int] = [i for i in undo_ids if i]

    def undo(self) -> None:
        for undo_id in reversed(self.undo_ids):
            call(engine().undo_run, undo_id=undo_id)
        self.undo_ids = []


@dataclass
class Result:
    rc: int
    stdout: str
    stderr: str
    duration: float
    handle: Handle = dataclasses.field(default_factory=lambda: Handle([]))

    @property
    def ok(self) -> bool:
        return self.rc == 0

    def json(self) -> Json:
        """stdout parsed as a JSON object (crictl -o json, kubectl -o json...), with typed reads:
        .json().objs("items"). ValueError if stdout is not JSON, JSONError if it is not an object."""
        return Json(get_dict(loads(self.stdout)))

    def json_list(self) -> "builtins.list[Json]":
        """stdout parsed as a JSON list of objects (ip -j, tc -j, nft -j); empty output is []."""
        return [Json(get_dict(item)) for item in get_list(loads(self.stdout or "[]"))]

    def lines(self) -> list[str]:
        """stdout's non-empty lines, stripped."""
        return [line.strip() for line in self.stdout.splitlines() if line.strip()]


@dataclass
class Boot:
    """A completed reboot: the boot ID changed (the engine makes sure of it). The times are UTC
    (RFC 3339)."""

    node: str
    old_boot_id: str
    new_boot_id: str
    issued_at: str  # the reboot method returned
    down_at: str | None  # ktest saw the node go down (None: it did not see it)
    up_at: str  # the node answered with the new boot ID


@dataclass
class WaitResult:
    ok: bool
    elapsed: float
    state: JSONValue

    def __bool__(self) -> bool:
        return self.ok


@dataclass
class JournalEntry:
    t: float  # seconds since boot
    unit: str
    message: str
    wall: float = 0.0  # unix seconds
    identifier: str = ""  # SYSLOG_IDENTIFIER


# Wall-clock margin for since/until in seconds since boot: the clock can be stepped after boot
# (NTP), so journalctl gets a wider window and the exact cut is on monotonic time.
CLOCK_MARGIN = 120.0

# A time for node.journal(since=, until=): seconds since the boot, an exact datetime, or a
# journalctl time string.
JournalTime: TypeAlias = float | datetime.datetime | str


def journalctl_args(boot: int | None = 0,
                    units: list[str] | None = None,
                    kernel: bool = False,
                    grep: str | None = None,
                    since: "JournalTime | None" = None,
                    until: "JournalTime | None" = None,
                    priority: str | None = None,
                    identifiers: list[str] | None = None,
                    fields: dict[str, str] | None = None,
                    boot_wall: float | None = None) -> list[str]:
    """The journalctl command for node.journal(). Seconds since boot need boot_wall."""
    cmd: list[str] = [
        "journalctl", "-o", "json", "--no-pager", "--output-fields=MESSAGE,_SYSTEMD_UNIT,SYSLOG_IDENTIFIER"
    ]
    if boot is not None:
        cmd += ["-b", str(boot)]
    if kernel:
        cmd.append("-k")
    for u in units or []:
        cmd += ["-u", u]
    for i in identifiers or []:
        cmd += ["-t", i]
    if priority:
        cmd += ["-p", priority]
    if grep:
        cmd += ["--case-sensitive=true", "-g", grep]
    for flag, value, margin in (("--since", since, -CLOCK_MARGIN), ("--until", until, CLOCK_MARGIN)):
        if isinstance(value, str):
            cmd.append(f"{flag}={value}")
        elif isinstance(value, datetime.datetime):
            # Unix seconds: the time zone of the node has no effect. Python cuts the exact time.
            cmd.append(f"{flag}=@{math.floor(value.timestamp()) if margin < 0 else math.ceil(value.timestamp())}")
        elif value is not None:
            assert boot_wall is not None
            cmd.append(f"{flag}=@{max(0, int(boot_wall + value + margin))}")
    for k, v in (fields or {}).items():
        cmd.append(f"{k}={v}")
    return cmd


@dataclass
class Journal:
    """Matching journal entries of one boot."""

    matched: int = 0
    entries: list[JournalEntry] = field(default_factory=list)
    groups: dict[str, int] = field(default_factory=dict)

    @property
    def first(self) -> float | None:
        if not self.entries:
            return None
        return self.entries[0].t


@dataclass
class Unit:
    """A systemd unit's state and milestones in seconds since boot (None = never)."""

    name: str
    active_state: str
    sub_state: str
    result: str
    restarts: int
    activating: float | None
    main_started: float | None
    active: float | None
    inactive: float | None


@dataclass
class BootTimeline:
    """Milestones of the node's current boot, all in seconds since boot."""

    boot_id: str
    uptime: float
    userspace: float | None
    boot_finished: float | None
    units: dict[str, Unit]
    failed: list[str]
    files: dict[str, float | None]
    processes: dict[str, float | None]

    def since(self, start: float | None, end: float | None) -> float | None:
        if start is None or end is None:
            return None
        return end - start


@dataclass
class Pod(Endpoint):
    """A pod as the API reports it. It is also a network endpoint: run() runs in the pod's network
    namespace, entered from its node with the node's own tools (see ktest.net)."""

    namespace: str
    name: str
    uid: str
    node: str | None
    phase: str
    state: str  # like kubectl's STATUS column
    ready: bool  # every container ready
    restarts: int
    deleting: bool
    raw: Json

    @classmethod
    def from_raw(cls, raw: Json) -> "Pod":
        main = raw.objs("status", "containerStatuses")
        statuses = raw.objs("status", "initContainerStatuses") + main
        deleting = bool(raw.str("metadata", "deletionTimestamp", default=""))
        phase = raw.str("status", "phase", default="Unknown")
        state = "Terminating" if deleting else phase
        if not deleting:
            for s in statuses:
                reason = s.str("state", "waiting", "reason", default="") if s.obj("state").get("waiting") else ""
                if reason:
                    state = reason
                    break
        return cls(
            namespace=raw.str("metadata", "namespace", default=""),
            name=raw.str("metadata", "name", default=""),
            uid=raw.str("metadata", "uid", default=""),
            node=raw.str("spec", "nodeName", default=None),
            phase=phase,
            state=state,
            ready=bool(main) and all(s.bool("ready", default=False) for s in main),
            restarts=sum(s.int("restartCount", default=0) for s in statuses),
            deleting=deleting,
            raw=raw,
        )

    @override
    @property
    def host(self) -> str:
        if not self.node:
            raise LookupError(f"pod {self.namespace}/{self.name} is not scheduled on a node")
        return self.node

    @override
    @property
    def label(self) -> str:
        return f"{self.namespace}/{self.name}"

    @override
    def run(self,
            cmd: str,
            sudo: bool = True,
            timeout: Duration = 60,
            stdin: str | None = None,
            check: bool = True,
            undo: str | None = None) -> "Result":
        """Run a command in the pod's network namespace, on its node. check=True raises CommandFailed unless
        it exits 0; undo=<cmd> runs in the namespace at cleanup."""
        undo_cmd = pod_netns_command(self.uid, undo) if undo is not None else None
        res = call(engine().exec,
                   node=self.host,
                   cmd=pod_netns_command(self.uid, cmd),
                   sudo=sudo,
                   timeout=seconds(timeout),
                   stdin=stdin,
                   undo_cmd=undo_cmd)
        if check and not res.ok:
            raise CommandFailed(self.label, cmd, res)
        return res

    @property
    def running(self) -> bool:
        """Phase Running, every container ready, not being deleted."""
        return self.phase == "Running" and self.ready and not self.deleting


def shell(cmd: str, timeout: Duration = 60, check: bool = True, env: dict[str, str] | None = None) -> Result:
    """Run sh -c cmd on this machine, in the site file's directory. The output also goes to the run
    log. check=True raises CommandFailed if the exit code is not 0."""
    res = call(engine().local_exec, cmd=cmd, timeout=seconds(timeout), env=dict(env) if env else None, stream=True)
    if check and not res.ok:
        raise CommandFailed("local", cmd, res)
    return res


class RebootMethod(abc.ABC):
    """How node.reboot() starts a reboot. A reboot method is a subclass that implements start().
    ktest.reboot has the built-in methods."""

    @abc.abstractmethod
    def start(self, node: "Node") -> None:
        """Start the reboot of the node. Return when the reboot is started. Raise an exception if the
        reboot did not start."""

    @property
    def name(self) -> str:
        """The name in the run log and the timeline."""
        return type(self).__name__


class Ssh(RebootMethod):
    """systemctl reboot over SSH. The reboot starts two seconds later, so the SSH session ends first."""

    @override
    def start(self, node: "Node") -> None:
        node.run("systemd-run --quiet --on-active=2 --timer-property=AccuracySec=1s systemctl reboot", timeout=60)


class Node(Endpoint):
    """A site node. It is also a network endpoint (its host network namespace, see ktest.net)."""

    def __init__(self, spec: "SiteNode", inventory: Callable[[], Json], test: "Test") -> None:
        self.name: str = spec.name
        self.address: str = spec.address
        self.user: str | None = spec.user or None
        self.in_cluster: bool = spec.in_cluster
        self._inventory = inventory
        self._test = test

    @override
    def __repr__(self) -> str:
        return f"Node({self.name})"

    # Groups and vars come from the site's Ansible inventory (site file `ansible.inventory`),
    # matched by node name; it is read once per run, the first time a test asks.

    @property
    def groups(self) -> list[str]:
        """The inventory groups this node is in, through child groups too ("all" left out).
        Empty if the node is not in the inventory."""
        return self._inventory().obj("hosts", self.name).strs("groups")

    @property
    def hostvars(self) -> Json:
        """The node's variables as a play sees hostvars[node]: its own merged over its groups' and all's."""
        hosts = self._inventory().obj("hosts")
        if self.name not in hosts:
            raise KeyError(f"node {self.name} is not in the Ansible inventory")
        return copy.deepcopy(hosts.obj(self.name, "hostvars"))

    @override
    @property
    def host(self) -> str:
        return self.name

    @override
    @property
    def label(self) -> str:
        return self.name

    @override
    def run(self,
            cmd: str,
            sudo: bool = True,
            timeout: Duration = 60,
            stdin: str | None = None,
            check: bool = True,
            undo: str | None = None) -> Result:
        """Run a command on the node over SSH. check=True raises CommandFailed unless it exits 0 (check=False
        to look at .rc yourself). undo=<cmd> is journalled before the command runs and runs at cleanup."""
        res = call(engine().exec,
                   node=self.name,
                   cmd=cmd,
                   sudo=sudo,
                   timeout=seconds(timeout),
                   stdin=stdin,
                   undo_cmd=undo)
        if check and not res.ok:
            raise CommandFailed(self.name, cmd, res)
        return res

    def boot_id(self) -> str:
        return call(engine().boot_id, node=self.name)

    def reachable(self, timeout: Duration = 30) -> bool:
        """Whether the node answers over SSH now (False while it is down or rebooting)."""
        try:
            return self.run("true", sudo=False, timeout=timeout, check=False).ok
        except KtestError:
            return False

    def reboot(self, via: RebootMethod | None = None, timeout: Duration = "15m") -> Boot:
        """Reboot the node in three steps:
        1. ktest checks the guards and reads the boot ID.
        2. The reboot method starts the reboot (default: Ssh, systemctl reboot over SSH).
        3. ktest waits for a new boot ID.
        Returns when the node answers with a new boot ID. Raises an exception if it does not.
        Running observations continue in the new boot, from before containerd and kubelet start."""
        method = via or Ssh()
        call(engine().reboot_begin, node=self.name, timeout=seconds(timeout), via=method.name)
        try:
            method.start(self)
        except BaseException as e:
            with contextlib.suppress(KtestError):  # the engine records the failed reboot; e is the cause
                call(engine().reboot_end, node=self.name, error=f"{type(e).__name__}: {e}")
            raise
        return call(engine().reboot_end, node=self.name)

    def replace_file(self, path: str, content: bytes, mode: str = "0644", undo: bool = True) -> Handle:
        """Replace the file at `path` with `content`. The new file is written next to it and renamed over
        it, so a running program is not changed ("Text file busy") and no reader sees a partial file.
        With undo (the default), the original stays as a hard link and cleanup renames it back; ktest
        refuses if a file is mounted over `path` or a copy from an earlier run is left. With
        undo=False, the change stays."""
        q = shlex.quote(path)
        d, base = os.path.split(path)
        new = shlex.quote(os.path.join(d, f".{base}.ktest-new"))
        orig = shlex.quote(os.path.join(d, f".{base}.ktest-orig"))
        if undo:
            self.run(f"if grep -q ' {path} ' /proc/self/mountinfo; then echo 'a file is mounted over {path}' >&2;"
                     f" exit 3; fi\nif [ -e {orig} ]; then echo '{orig} exists: an earlier run did not restore"
                     f" {path}' >&2; exit 3; fi")
        sha = hashlib.sha256(content).hexdigest()
        upload = self.run(
            f"set -e\nbase64 -d > {new}\nchmod {mode} {new}\necho '{sha}  {new}' | sha256sum -c >/dev/null",
            stdin=base64.b64encode(content).decode(),
            timeout=300,
            undo=f"rm -f {new}" if undo else None)
        if not undo:
            self.run(f"mv -f {new} {q}")
            return Handle([])
        swap = self.run(f"set -e\nln {q} {orig}\nmv -f {new} {q}", undo=f"if [ -e {orig} ]; then mv -f {orig} {q}; fi")
        return Handle(upload.handle.undo_ids + swap.handle.undo_ids)

    def file(self, path: str) -> str | None:
        """The file's content, or None if it does not exist (read-only; sysctls are files too:
        node.file("/proc/sys/net/ipv4/ip_forward"))."""
        res = self.run(
            f"cat -- {shlex.quote(path)} 2>/dev/null || {{ test -e {shlex.quote(path)} && exit 2; exit 3; }}",
            check=False)
        if res.rc == 3:
            return None
        if not res.ok:
            raise CommandFailed(self.name, f"cat {path}", res)
        return res.stdout

    def has_file(self, path: str) -> bool:
        """Whether the path exists on the node (a file, directory or anything else)."""
        res = self.run(f"test -e {shlex.quote(path)}", check=False)
        if res.rc not in (0, 1):
            raise CommandFailed(self.name, f"test -e {path}", res)
        return res.ok

    def processes(self, comm: str) -> "builtins.list[Process]":
        """The processes whose command name (comm, at most 15 characters) matches the regexp `comm`,
        for example node.processes(r"^(iptables|ip6tables|portmap)$")."""
        pattern = re.compile(comm)
        found: builtins.list[Process] = []
        for line in self.run("ps -eo pid=,ppid=,etimes=,comm=", sudo=False).lines():
            pid, ppid, age, name = line.split(None, 3)
            if pattern.search(name):
                found.append(Process(int(pid), int(ppid), float(age), name))
        return found

    def pods(self) -> "builtins.list[Pod]":
        """The pods the API has scheduled on this node, all namespaces."""
        return self._test.k8s.pods(node=self)

    def k8s_object(self) -> Json | None:
        """The API's Node object for this node (None if it is not in the cluster)."""
        return self._test.k8s.get("v1", "Node", self.name)

    def cordon(self) -> None:
        """Stop new pods on the node (spec.unschedulable). The undo uncordons the node."""
        self._test.k8s.patch("v1",
                             "Node",
                             self.name, {"spec": {
                                 "unschedulable": True
                             }},
                             undo={"spec": {
                                 "unschedulable": False
                             }})

    def uncordon(self) -> None:
        """Let new pods run on the node again. This change has no undo."""
        self._test.k8s.patch("v1", "Node", self.name, {"spec": {"unschedulable": False}}, undo=False)

    def collect(self, name: str, cmd: str, sudo: bool = True) -> None:
        """Register a read-only command whose output is saved to
        collect/<node>/<name> at the end of the run, on every exit path."""
        call(engine().register_collector, node=self.name, name=name, cmd=cmd, sudo=sudo)

    def journal(
        self,
        units: list[str] | None = None,
        grep: str | None = None,
        group: str | None = None,
        boot: int | None = 0,
        kernel: bool = False,
        since: "JournalTime | None" = None,
        until: "JournalTime | None" = None,
        priority: str | None = None,
        identifiers: list[str] | None = None,
        fields: dict[str, str] | None = None,
        max_entries: int = 500,
    ) -> Journal:
        """Journal entries of a boot (0: the current boot, -1: the previous boot, None: all boots), with
        times in seconds since that boot.

        journalctl filters on the node, so only matching entries come back:
        units (-u), kernel (-k), identifiers (-t), priority (-p, e.g. "err" or "0..3"), fields
        ({"_PID": "1234"}: FIELD=value matches), and grep (-g; the regexp is checked again in Python,
        and journalctl without pattern support returns everything for Python to filter).
        since/until: seconds since that boot (exact; needs a boot), a datetime (exact; without a time
        zone, it is the local time of this machine), or a journalctl time string ("-5m",
        "2026-12-08 10:00:00": the local time of the node, unless it ends in UTC).
        `group` counts the matches by the first capture group. `matched` counts all matches;
        `entries` holds the first max_entries."""
        base = None
        if isinstance(since, (int, float)) or isinstance(until, (int, float)):
            if boot is None:
                raise ValueError("since/until in seconds since boot need a boot (boot=None is all boots)")
            base = self._boot_wall(boot)
        cmd = journalctl_args(boot=boot,
                              units=units,
                              kernel=kernel,
                              grep=grep,
                              since=since,
                              until=until,
                              priority=priority,
                              identifiers=identifiers,
                              fields=fields,
                              boot_wall=base)
        res = self.run(shlex.join(cmd), timeout=300, check=False)
        if grep and res.rc != 0 and "pattern" in res.stderr.lower():  # journalctl built without PCRE2
            res = self.run(shlex.join([a for a in cmd if a not in ("-g", grep, "--case-sensitive=true")]),
                           timeout=300,
                           check=False)
        pattern = re.compile(grep) if grep else None
        grouping = re.compile(group) if group else None
        lo = since if isinstance(since, (int, float)) else None
        hi = until if isinstance(until, (int, float)) else None
        wall_lo = since.timestamp() if isinstance(since, datetime.datetime) else None
        wall_hi = until.timestamp() if isinstance(until, datetime.datetime) else None
        out = Journal()
        for line in res.stdout.splitlines():
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            msg = e.get("MESSAGE", "")
            if isinstance(msg, list):
                msg = bytes(msg).decode(errors="replace")
            t = int(e.get("__MONOTONIC_TIMESTAMP", 0)) / 1e6
            wall = int(e.get("__REALTIME_TIMESTAMP", 0)) / 1e6
            if (lo is not None and t < lo) or (hi is not None and t > hi):
                continue
            if (wall_lo is not None and wall < wall_lo) or (wall_hi is not None and wall > wall_hi):
                continue
            if pattern and not pattern.search(msg):
                continue
            out.matched += 1
            if grouping:
                m = grouping.search(msg)
                if m:
                    key = m.group(0)
                    if m.groups():
                        key = m.group(1)
                    out.groups[key] = out.groups.get(key, 0) + 1
            if len(out.entries) < max_entries:
                out.entries.append(
                    JournalEntry(t=round(t, 3),
                                 unit=e.get("_SYSTEMD_UNIT", ""),
                                 message=msg,
                                 wall=wall,
                                 identifier=e.get("SYSLOG_IDENTIFIER", "")))
        return out

    def _boot_wall(self, boot: int) -> float:
        """Wall time (unix seconds) at the start of a boot, from one of its journal entries."""
        res = self.run(shlex.join(["journalctl", "-b",
                                   str(boot), "-n", "1", "-o", "json", "--output-fields=_BOOT_ID"]),
                       timeout=60)
        e = json.loads(res.stdout.splitlines()[-1])
        return (int(e["__REALTIME_TIMESTAMP"]) - int(e["__MONOTONIC_TIMESTAMP"])) / 1e6

    def boot_timeline(self,
                      units: list[str] | None = None,
                      files: list[str] | None = None,
                      processes: list[str] | None = None) -> BootTimeline:
        """Boot milestones from systemd (units started/active, failed units),
        file appearance (mtime) and the start of the oldest process per name."""
        head = self.run(
            "cat /proc/sys/kernel/random/boot_id; cut -d' ' -f1 /proc/uptime; awk '/^btime/ {print $2}' /proc/stat; "
            "systemctl show -p UserspaceTimestampMonotonic -p FinishTimestampMonotonic",
            check=True,
        ).stdout.splitlines()
        boot_id, uptime, btime = head[0], float(head[1]), int(head[2])
        manager = _props("\n".join(head[3:]))
        timeline = BootTimeline(
            boot_id=boot_id,
            uptime=uptime,
            userspace=_usec(manager.get("UserspaceTimestampMonotonic")),
            boot_finished=_usec(manager.get("FinishTimestampMonotonic")),
            units={},
            failed=[],
            files={},
            processes={},
        )
        if units:
            props = ("Id,LoadState,ActiveState,SubState,Result,NRestarts,InactiveExitTimestampMonotonic,"
                     "ExecMainStartTimestampMonotonic,ActiveEnterTimestampMonotonic,InactiveEnterTimestampMonotonic")
            out = self.run(f"systemctl show -p {props} -- {shlex.join(units)}", check=True).stdout
            for block in out.split("\n\n"):
                p = _props(block)
                if not p.get("Id") or p.get("LoadState") == "not-found":
                    continue
                timeline.units[p["Id"]] = Unit(
                    name=p["Id"],
                    active_state=p.get("ActiveState", ""),
                    sub_state=p.get("SubState", ""),
                    result=p.get("Result", ""),
                    restarts=int(p.get("NRestarts") or 0),
                    activating=_usec(p.get("InactiveExitTimestampMonotonic")),
                    main_started=_usec(p.get("ExecMainStartTimestampMonotonic")),
                    active=_usec(p.get("ActiveEnterTimestampMonotonic")),
                    inactive=_usec(p.get("InactiveEnterTimestampMonotonic")),
                )
        failed = self.run("systemctl list-units --state=failed --plain --no-legend --no-pager", check=False).stdout
        timeline.failed = [line.split()[0] for line in failed.splitlines() if line.strip()]
        for f in files or []:
            res = self.run(f"stat -c %Y {shlex.quote(f)}", check=False)
            timeline.files[f] = None
            if res.ok:
                timeline.files[f] = float(int(res.stdout) - btime)
        for name in processes or []:
            res = self.run(f"pid=$(pgrep -xo {shlex.quote(name)}) && awk '{{print $22}}' /proc/$pid/stat", check=False)
            timeline.processes[name] = None
            if res.ok and res.stdout.strip():
                timeline.processes[name] = int(res.stdout) / 100  # clock ticks (USER_HZ 100) to seconds
        return timeline


def _dataclass_json(value: "DataclassInstance") -> JSONValue:
    """A dataclass (a Pod, a BootTimeline, a sampler segment...) as JSON; fields that are not JSON become strings."""
    return loads(json.dumps(dataclasses.asdict(value), default=str))


def _as_json(value: "Evidence") -> JSONValue:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(k): _as_json(v) for k, v in value.items()}
    if isinstance(value, Sequence):
        return [_as_json(v) for v in value]
    return _dataclass_json(value)


def _props(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out[key] = value
    return out


def _usec(value: str | None) -> float | None:
    if not value or value == "0":
        return None
    return round(int(value) / 1e6, 3)


class NodeGroup(builtins.list[Node]):
    """A list of nodes that can run a function on all of them at the same time."""

    def run(self, fn: Callable[[Node], T]) -> builtins.list[T]:
        """Call fn(node) on every node at the same time, one thread each, and return
        the results in node order. Waits for all of them; if any raised, raises the
        first failure in node order, with the other failed nodes noted on it."""
        if not self:
            return []
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(self), thread_name_prefix="ktest-run") as pool:
            futures = [pool.submit(fn, node) for node in self]
            concurrent.futures.wait(futures)
        failed = [(node, f.exception()) for node, f in zip(self, futures) if f.exception() is not None]
        if failed:
            first = failed[0][1]
            assert first is not None
            first.add_note(f"failed on {len(failed)} of {len(self)} nodes: {', '.join(n.name for n, _ in failed)}")
            for node, error in failed[1:]:
                first.add_note(f"{node.name}: {error!r}")
            raise first
        return [f.result() for f in futures]


class Nodes:

    def __init__(self, test: "Test") -> None:
        self._test = test
        self._nodes: list[Node] | None = None
        self._inventory_data: Json | None = None
        self._inventory_lock = threading.Lock()

    def _load(self) -> list[Node]:
        if self._nodes is None:
            self._nodes = [Node(spec, self._inventory, self._test) for spec in call(engine().node_list)]
        return self._nodes

    def _inventory(self) -> Json:
        with self._inventory_lock:  # nodes may ask from several threads at once
            if self._inventory_data is None:
                self._inventory_data = Json(get_dict(call(engine().inventory)))
            return self._inventory_data

    def __iter__(self) -> Iterator[Node]:
        return iter(self._load())

    def __len__(self) -> int:
        return len(self._load())

    def __getitem__(self, index: int) -> Node:
        return self._load()[index]

    def run(self, fn: Callable[[Node], T]) -> builtins.list[T]:
        """Call fn(node) on every node at the same time (see NodeGroup.run)."""
        return NodeGroup(self._load()).run(fn)

    def get(self, name: str) -> Node:
        for n in self._load():
            if n.name == name:
                return n
        raise KeyError(f"no node {name!r}; nodes: {[n.name for n in self._load()]}")

    def others(self, node: "Node | str") -> NodeGroup:
        """Every site node but this one."""
        return NodeGroup(n for n in self._load() if n.name != _name(node))

    def group(self, name: str) -> NodeGroup:
        """The nodes in an inventory group, sorted by name: t.nodes.group("workers")[0] selects one
        node. If the group has no node, the test fails."""
        found = NodeGroup(sorted((n for n in self._load() if name in n.groups), key=lambda n: n.name))
        if not found:
            groups = sorted({g for n in self._load() for g in n.groups})
            raise KtestError(f"no node in the inventory group {name!r} (groups: {', '.join(groups) or 'none'})")
        return found


def _plain_map(m: Mapping[str, JSONInput] | None) -> JSON | None:
    """A mapping of JSON-shaped values as a dict of plain JSON values."""
    if m is None:
        return None
    return {str(k): plain(v) for k, v in m.items()}


class K8s:

    def apply(self,
              manifest: str | Mapping[str, JSONInput] | Sequence[Mapping[str, JSONInput]],
              undo: bool = True) -> Handle:
        """Server-side apply YAML/JSON text, a dict, or a list of dicts. Objects
        are labelled ktest.io/run=<run id> and deleted at cleanup unless undo=False
        (which is required to change objects this run did not create)."""
        if isinstance(manifest, Mapping):
            text = json.dumps(plain(manifest))
        elif isinstance(manifest, str):
            text = manifest
        else:
            text = "\n---\n".join(json.dumps(plain(m)) for m in manifest)
        return Handle(call(engine().k8s_apply, manifest=text, with_undo=undo))

    def get(self, api_version: str, kind: str, name: str, namespace: str | None = None) -> Json | None:
        found = call(engine().k8s_get, api_version=api_version, kind=kind, name=name, namespace=namespace)
        return Json(found) if found is not None else None

    def list(
        self,
        api_version: str,
        kind: str,
        namespace: str | None = None,
        all_namespaces: bool = False,
        label_selector: str | None = None,
        field_selector: str | None = None,
    ) -> builtins.list[Json]:
        items = call(engine().k8s_list,
                     api_version=api_version,
                     kind=kind,
                     namespace=namespace,
                     all_namespaces=all_namespaces,
                     label_selector=label_selector,
                     field_selector=field_selector)
        return [Json(get_dict(i)) for i in items]

    def pods(self,
             namespace: str | None = None,
             selector: str | None = None,
             node: "Node | str | None" = None,
             name: str | None = None) -> builtins.list[Pod]:
        """Pods by namespace (None = all), label selector, node and/or name regexp."""
        fields = None
        if node:
            fields = f"spec.nodeName={_name(node)}"
        items = self.list("v1",
                          "Pod",
                          namespace=namespace,
                          all_namespaces=namespace is None,
                          label_selector=selector,
                          field_selector=fields)
        pods = [Pod.from_raw(i) for i in items]
        if name:
            pattern = re.compile(name)
            pods = [p for p in pods if pattern.search(p.name)]
        return pods

    def running_pods(self,
                     namespace: str | None = None,
                     selector: str | None = None,
                     node: "Node | str | None" = None,
                     name: str | None = None) -> builtins.list[Pod]:
        """The pods() that run: phase Running, each container ready, and not being deleted."""
        return [p for p in self.pods(namespace, selector, node, name) if p.running]

    def namespace(self, name: str, labels: Mapping[str, str] | None = None, undo: bool = True) -> str:
        """Create the namespace `name` and return the name. At cleanup, ktest deletes the namespace and
        all objects in it (undo=False: the namespace stays)."""
        metadata: dict[str, JSONInput] = {"name": name}
        if labels:
            metadata["labels"] = dict(labels)
        self.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": metadata}, undo=undo)
        return name

    def label(self,
              api_version: str,
              kind: str,
              name: str,
              labels: Mapping[str, str | None],
              namespace: str | None = None,
              undo: bool = True) -> Handle:
        """Set labels on an object. None removes a label. At cleanup, ktest sets the old values again
        (undo=False: the change stays). For example: t.k8s.label("v1", "Node", "beelink", {"lab/flannel": None})."""
        return self._metadata("labels", api_version, kind, name, labels, namespace, undo)

    def annotate(self,
                 api_version: str,
                 kind: str,
                 name: str,
                 annotations: Mapping[str, str | None],
                 namespace: str | None = None,
                 undo: bool = True) -> Handle:
        """Set annotations on an object, as label() sets labels."""
        return self._metadata("annotations", api_version, kind, name, annotations, namespace, undo)

    def _metadata(self, part: str, api_version: str, kind: str, name: str, values: Mapping[str, str | None],
                  namespace: str | None, undo: bool) -> Handle:
        patch: JSONInput = {"metadata": {part: dict(values)}}
        if not undo:
            return self.patch(api_version, kind, name, patch, undo=False, namespace=namespace)
        current = self.get(api_version, kind, name, namespace=namespace)
        if current is None:
            raise KtestError(f"{kind} {name} does not exist")
        old = current.obj("metadata", part) if current.has("metadata", part) else Json({})
        restore: JSONInput = {"metadata": {part: {k: old.str(k) if old.has(k) else None for k in values}}}
        return self.patch(api_version, kind, name, patch, undo=restore, namespace=namespace)

    def patch(self,
              api_version: str,
              kind: str,
              name: str,
              patch: JSONInput,
              *,
              undo: JSONInput | Literal[False],
              namespace: str | None = None,
              type: str = "merge") -> Handle:
        """Patch an object. `undo` is the patch (same type) that reverts it, applied at cleanup; undo=False
        keeps the change on purpose (there is no automatic undo for a patch)."""
        undo_patch = None if undo is False else undo
        undo_id = call(engine().k8s_patch,
                       api_version=api_version,
                       kind=kind,
                       name=name,
                       namespace=namespace,
                       type=type,
                       patch=plain(patch),
                       undo_patch=None if undo_patch is None else plain(undo_patch))
        return Handle([undo_id])

    def delete(self, api_version: str, kind: str, name: str, namespace: str | None = None, wait: Duration = 0) -> None:
        call(engine().k8s_delete,
             api_version=api_version,
             kind=kind,
             name=name,
             namespace=namespace,
             wait=seconds(wait))

    def scale(self, kind: str, name: str, namespace: str, replicas: int, undo: int | None = None) -> Handle:
        """Set the replicas of a Deployment, StatefulSet or ReplicaSet. `undo` is the count to set at
        cleanup (None: no undo, for example for objects the run deletes anyway)."""
        return self.patch("apps/v1",
                          kind,
                          name, {"spec": {
                              "replicas": replicas
                          }},
                          undo=False if undo is None else {"spec": {
                              "replicas": undo
                          }},
                          namespace=namespace)

    def rollout_restart(self, kind: str, name: str, namespace: str) -> None:
        """What `kubectl rollout restart` does: stamp the pod template so the controller rolls every pod."""
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        patch = {"spec": {"template": {"metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": stamp}}}}}
        self.patch("apps/v1", kind, name, patch, undo=False, namespace=namespace, type="strategic")

    def boot_id(self, node: "Node | str") -> str:
        """The boot ID the API reports for the node (status.nodeInfo.bootID)."""
        obj = self.get("v1", "Node", _name(node)) or Json()
        return obj.str("status", "nodeInfo", "bootID", default="")


class Ansible:

    def play(
        self,
        play: str,
        limit: "Node | str | None" = None,
        vars: Mapping[str, JSONInput] | None = None,
        undo_vars: Mapping[str, JSONInput] | None = None,
        undo_play: str | None = None,
        undo_limit: str | None = None,
        env: dict[str, str] | None = None,
    ) -> Handle:
        """Run an Ansible play (path relative to the site's ansible.project_dir).
        With undo_vars and/or undo_play, the undo play is journalled first and
        runs at cleanup, e.g. vars={"mode": "install"}, undo_vars={"mode": "uninstall"}."""
        undo_id = call(engine().play,
                       play=play,
                       limit=_optional_name(limit),
                       vars=_plain_map(vars),
                       undo_vars=_plain_map(undo_vars),
                       undo_play=undo_play,
                       undo_limit=undo_limit,
                       env=dict(env) if env else None)
        return Handle([undo_id])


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


class Observation:
    """Samplers running on nodes; see Test.observe."""

    def __init__(self, obs_id: int, samplers: list[str]) -> None:
        self.id = obs_id
        self.samplers = samplers
        self.segments: dict[str, list[Segment]] = {}
        self.stopped = False

    def stop(self) -> None:
        if self.stopped:
            return
        self.stopped = True
        nodes = Json(call(engine().observe_stop, observation_id=self.id))
        for node in nodes:
            self.segments[node] = [
                Segment(
                    seq=s.int("seq"),
                    boot_id=s.str("boot_id", default=""),
                    from_boot=s.bool("from_boot", default=False),
                    started=s.float("started", default=0.0),
                    stopped=s.float("stopped", default=0.0),
                    path=s.str("path", default=""),
                    summaries={k: s.obj("summaries", k)
                               for k in s.obj("summaries")},
                    errors={k: s.str("errors", k)
                            for k in s.obj("errors")},
                ) for s in nodes.objs(node)
            ]

    def summary(self, sampler: str, node: "Node | str") -> Json:
        """A sampler's summary for the node's latest boot."""
        segments = self.segments.get(_name(node)) or []
        if not segments:
            return Json()
        return segments[-1].summaries.get(sampler) or Json()


class Wait:

    def __init__(self, test: "Test") -> None:
        self._t = test

    def _finish(self, what: str, result: WaitResult, on_timeout: OnTimeout, record: str | None,
                node: "Node | str | None") -> WaitResult:
        if record:
            self._t.check(record, result.ok, node=node, evidence={"elapsed": result.elapsed, "state": result.state})
        if not result.ok and on_timeout == "raise":
            raise WaitTimeout(what, result)
        return result

    def node_ready(self,
                   node: "Node | str",
                   boot_id: str | None = None,
                   timeout: Duration = "10m",
                   on_timeout: OnTimeout = "raise",
                   record: str | None = None) -> WaitResult:
        """Node Ready in the API (and reporting boot_id, if given). on_timeout="return" gives a falsy
        WaitResult instead of raising; record=<name> records the outcome as a check."""
        result = call(engine().wait_node_ready, node=_name(node), boot_id=boot_id, timeout=seconds(timeout))
        return self._finish(f"{_name(node)} Ready", result, on_timeout, record, node)

    def pods_settled(
        self,
        node: "Node | str",
        namespace: str | None = None,
        timeout: Duration = "10m",
        interval: Duration = "5s",
        on_timeout: OnTimeout = "raise",
        record: str | None = None,
    ) -> WaitResult:
        """Every pod on the node Running+Ready or finished, none Terminating.
        on_timeout="return" gives a falsy WaitResult instead of raising; record=<name>
        records the outcome as a check."""
        result = call(engine().wait_pods_settled,
                      node=_name(node),
                      namespace=namespace,
                      timeout=seconds(timeout),
                      interval=seconds(interval))
        return self._finish(f"pods settled on {_name(node)}", result, on_timeout, record, node)

    def new_boot(self,
                 node: "Node | str",
                 old_boot_id: str,
                 timeout: Duration = "30m",
                 interval: Duration = 1,
                 stopping: threading.Event | None = None) -> bool:
        """Wait until the API reports a boot ID other than old_boot_id for the node. False if `stopping`
        was set first; WaitTimeout after `timeout`."""

        def changed() -> bool:
            try:
                current = self._t.k8s.boot_id(node)
            except (KtestError, JSONError):
                return False  # the API may be unreachable while the node reboots
            return bool(current) and current != old_boot_id

        return self.until(changed,
                          timeout=timeout,
                          interval=interval,
                          what=f"{_name(node)} new boot in the API",
                          stopping=stopping,
                          on_timeout="raise") is not None

    @overload
    def until(self,
              fn: Callable[[], T | None | Literal[False]],
              timeout: Duration = 600,
              interval: Duration = 5,
              what: str = "condition",
              on_timeout: Literal["raise"] = "raise",
              stopping: None = None,
              status: Callable[[], object] | None = None) -> T:
        ...

    @overload
    def until(self,
              fn: Callable[[], T | None | Literal[False]],
              timeout: Duration = 600,
              interval: Duration = 5,
              what: str = "condition",
              on_timeout: OnTimeout = "raise",
              stopping: threading.Event | None = None,
              status: Callable[[], object] | None = None) -> T | None:
        ...

    def until(self,
              fn: Callable[[], T | None | Literal[False]],
              timeout: Duration = 600,
              interval: Duration = 5,
              what: str = "condition",
              on_timeout: OnTimeout = "raise",
              stopping: threading.Event | None = None,
              status: Callable[[], object] | None = None) -> T | None:
        """Poll fn() every `interval` until it returns a truthy value, and return that value. After
        `timeout`: raise WaitTimeout, or with on_timeout="return" return None. If `stopping` is set
        first, return None. Each PROGRESS_EVERY seconds the log shows that the wait continues (not for a
        wait with `stopping`: it runs in a background task), with
        status() if given (for example "40 of 99 pods run")."""
        started = time.monotonic()
        reported = started
        stop = stopping or threading.Event()
        while not stop.is_set():
            value = fn()
            if value:
                return value
            elapsed = time.monotonic() - started
            if stopping is None and time.monotonic() - reported >= PROGRESS_EVERY:
                reported = time.monotonic()
                self._t.log(progress_line(what, elapsed, seconds(timeout), status() if status else None))
            if elapsed > seconds(timeout):
                if on_timeout == "raise":
                    raise WaitTimeout(what, WaitResult(ok=False, elapsed=elapsed, state=None))
                return None
            stop.wait(seconds(interval))
        return None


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

    def node(self, name: str) -> Node:
        return self.nodes.get(name)

    def log(self, message: object) -> None:
        call(engine().log_line, message=str(message))

    def _event(self, name: str, node: "Node | str | None" = None, **attrs: JSONInput) -> None:
        call(engine().event, name=name, node=_optional_name(node), attrs=_plain_map(attrs) if attrs else None)

    def check(self,
              name: str,
              ok: "bool | WaitResult",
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
        if isinstance(nodes, list):
            names = [_name(n) for n in nodes]
        else:
            names = [_name(nodes)]
        obs_id = call(engine().observe_start, nodes=names, samplers=list(samplers), max_duration=seconds(max_duration))
        obs = Observation(obs_id, list(samplers))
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
