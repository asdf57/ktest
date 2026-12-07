"""The `t` object a scenario receives. Every method is one engine call (or a few
plain commands over SSH); the engine does the work, journals undo for every
change, and cleans up on any exit, so scenarios never write cleanup code."""

import builtins
import concurrent.futures
import contextlib
import copy
import functools
import json
import re
import shlex
import string
import threading
import time
import traceback
from collections.abc import Callable, Generator, Iterator
from dataclasses import dataclass, field
from typing import Any, Literal, overload, override

from ._rpc import JSON, Cancelled, KtestError, call
from .net import Endpoint, pod_netns_command

type Duration = str | int | float
type Severity = Literal["fail", "warn"]
type OnTimeout = Literal["raise", "return"]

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


@dataclass(frozen=True)
class BootCommand:
    """A command to run once in a node's next boot, `at` seconds since boot (see Node.at_boot)."""

    at: float
    command: str


class CommandFailed(Exception):
    """A node command exited non-zero and check=True."""

    def __init__(self, node: str, cmd: str, result: "Result") -> None:
        super().__init__(f"{node}: `{cmd}` exited {result.rc}: {result.stderr.strip()[:500]}")
        self.result = result


class WaitTimeout(Exception):
    """A wait ran out of time; .result.state holds what was last observed."""

    def __init__(self, what: str, result: "WaitResult") -> None:
        super().__init__(f"{what} not reached after {result.elapsed:.0f}s; last state: {json.dumps(result.state)[:1000]}")
        self.result = result


class Handle:
    """A change with a journalled undo. undo() reverts it now; release() keeps it."""

    def __init__(self, undo_ids: list[int | None]) -> None:
        self.undo_ids: list[int] = [i for i in undo_ids if i]
        self.refs: list[JSON] = []

    def undo(self) -> None:
        for undo_id in reversed(self.undo_ids):
            call("undo.run", id=undo_id)
        self.undo_ids = []

    def release(self) -> None:
        for undo_id in self.undo_ids:
            call("undo.release", id=undo_id)
        self.undo_ids = []


@dataclass
class Result:
    rc: int
    stdout: str
    stderr: str
    duration: float
    dry_run: bool
    handle: Handle

    @classmethod
    def from_raw(cls, raw: JSON) -> "Result":
        return cls(
            rc=int(raw.get("rc", 0)),
            stdout=str(raw.get("stdout", "")),
            stderr=str(raw.get("stderr", "")),
            duration=float(raw.get("duration", 0.0)),
            dry_run=bool(raw.get("dry_run", False)),
            handle=Handle([raw.get("undo_id")]),
        )

    @property
    def ok(self) -> bool:
        return self.rc == 0


@dataclass
class Boot:
    """A completed reboot: the boot ID changed (the engine guarantees it)."""

    raw: JSON
    node: str | None
    old_boot_id: str | None
    new_boot_id: str | None
    dry_run: bool

    @classmethod
    def from_raw(cls, raw: JSON) -> "Boot":
        return cls(raw, raw.get("node"), raw.get("old_boot_id"), raw.get("new_boot_id"), bool(raw.get("dry_run", False)))


@dataclass
class WaitResult:
    ok: bool
    elapsed: float
    state: Any

    def __bool__(self) -> bool:
        return self.ok


@dataclass
class JournalEntry:
    t: float  # seconds since boot
    unit: str
    message: str


@dataclass
class Journal:
    """Matching journal entries of one boot. With split=T, before/after count
    the entries at or before / after T seconds since boot."""

    matched: int = 0
    entries: list[JournalEntry] = field(default_factory=list)
    groups: dict[str, int] = field(default_factory=dict)
    before: int = 0
    after: int = 0

    @property
    def first(self) -> float | None:
        if not self.entries:
            return None
        return self.entries[0].t

    @property
    def last(self) -> float | None:
        if not self.entries:
            return None
        return self.entries[-1].t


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
    """A pod as the API reports it. It is also a network endpoint: read/exec run in the pod's network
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
    raw: JSON

    @classmethod
    def from_raw(cls, raw: JSON) -> "Pod":
        meta, spec, status = raw.get("metadata", {}), raw.get("spec", {}), raw.get("status", {})
        statuses = (status.get("initContainerStatuses") or []) + (status.get("containerStatuses") or [])
        state = status.get("phase", "Unknown")
        if meta.get("deletionTimestamp"):
            state = "Terminating"
        if not meta.get("deletionTimestamp"):
            for s in statuses:
                waiting = (s.get("state") or {}).get("waiting")
                if waiting and waiting.get("reason"):
                    state = waiting["reason"]
                    break
        main = status.get("containerStatuses") or []
        return cls(
            namespace=meta.get("namespace", ""),
            name=meta.get("name", ""),
            uid=meta.get("uid", ""),
            node=spec.get("nodeName"),
            phase=status.get("phase", "Unknown"),
            state=state,
            ready=bool(main) and all(s.get("ready") for s in main),
            restarts=sum(int(s.get("restartCount", 0)) for s in statuses),
            deleting=bool(meta.get("deletionTimestamp")),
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
    def read(self, cmd: str, sudo: bool = True, timeout: Duration = 60, stdin: str | None = None, check: bool = False) -> "Result":
        """Run a read-only command in the pod's network namespace (also runs in --dry-run)."""
        raw = call("node.exec", node=self.host, cmd=pod_netns_command(self.uid, cmd), sudo=sudo, timeout=timeout,
                   stdin=stdin, readonly=True)
        res = Result.from_raw(raw)
        if check and not res.ok:
            raise CommandFailed(self.label, cmd, res)
        return res

    def exec(self, cmd: str, sudo: bool = True, timeout: Duration = 60, stdin: str | None = None, check: bool = True,
             undo: str | None = None) -> "Result":
        """Run a command that may change the pod's network namespace; with undo=<cmd>, that command runs in it
        at cleanup. Skipped in --dry-run."""
        undo_cmd = None
        if undo is not None:
            undo_cmd = pod_netns_command(self.uid, undo)
        raw = call("node.exec", node=self.host, cmd=pod_netns_command(self.uid, cmd), sudo=sudo, timeout=timeout,
                   stdin=stdin, undo=undo_cmd)
        res = Result.from_raw(raw)
        if check and not res.ok and not res.dry_run:
            raise CommandFailed(self.label, cmd, res)
        return res

    @property
    def running(self) -> bool:
        """Phase Running, every container ready, not being deleted."""
        return self.phase == "Running" and self.ready and not self.deleting


class Node(Endpoint):
    """A site node. It is also a network endpoint (its host network namespace, see ktest.net)."""

    def __init__(self, raw: JSON, inventory: Callable[[], JSON], test: "Test | None" = None) -> None:
        self.name: str = raw["name"]
        self.address: str = raw["address"]
        self.user: str | None = raw.get("user")
        self.in_cluster: bool = raw["in_cluster"]
        self._inventory = inventory
        self._test = test

    @override
    def __repr__(self) -> str:
        return f"Node({self.name})"

    def __getattr__(self, name: str) -> Callable[..., Any]:
        """node.<action>(...): a site action (ktest.action), called as fn(t, node, ...)."""
        found = None if name.startswith("_") else _actions.get(name)
        if found is None:
            known = ", ".join(sorted(_actions)) or "none (list action files under `actions:` in the site file)"
            raise AttributeError(f"Node has no method or site action {name!r}; site actions: {known}")
        if self._test is None:
            raise RuntimeError(f"node {self.name} does not belong to a test; site actions need one")
        return functools.partial(found, self._test, self)

    # Groups and vars come from the site's Ansible inventory (site file `ansible.inventory`),
    # matched by node name; it is read once per run, the first time a test asks.

    @property
    def groups(self) -> list[str]:
        """The inventory groups this node is in, through child groups too ("all" left out).
        Empty if the node is not in the inventory."""
        host = self._inventory()["hosts"].get(self.name)
        return list(host["groups"]) if host else []

    @property
    def hostvars(self) -> JSON:
        """The node's variables as a play sees hostvars[node]: its own merged over its groups' and all's."""
        host = self._inventory()["hosts"].get(self.name)
        if host is None:
            raise KeyError(f"node {self.name} is not in the Ansible inventory")
        return copy.deepcopy(host["hostvars"])

    @property
    def groupvars(self) -> dict[str, JSON]:
        """Each of the node's groups' own variables, by group name, "all" included:
        node.groupvars["k8s_coordinators"]["api_port"]. hostvars has them merged."""
        groups = self._inventory()["groups"]
        return {g: copy.deepcopy(groups[g]) for g in ["all", *self.groups] if g in groups}

    @override
    @property
    def host(self) -> str:
        return self.name

    @override
    @property
    def label(self) -> str:
        return self.name

    def exec(self, cmd: str, sudo: bool = True, timeout: Duration = 60, stdin: str | None = None, check: bool = True, undo: str | None = None) -> Result:
        """Run a command that may change the node. With undo=<cmd>, that command
        is journalled first and runs at cleanup. Skipped in --dry-run."""
        res = Result.from_raw(call("node.exec", node=self.name, cmd=cmd, sudo=sudo, timeout=timeout, stdin=stdin, undo=undo))
        if check and not res.ok:
            raise CommandFailed(self.name, cmd, res)
        return res

    @override
    def read(self, cmd: str, sudo: bool = True, timeout: Duration = 60, stdin: str | None = None, check: bool = False) -> Result:
        """Run a read-only command (also runs in --dry-run)."""
        res = Result.from_raw(call("node.exec", node=self.name, cmd=cmd, sudo=sudo, timeout=timeout, stdin=stdin, readonly=True))
        if check and not res.ok:
            raise CommandFailed(self.name, cmd, res)
        return res

    def boot_id(self) -> str:
        return str(call("node.boot_id", node=self.name)["boot_id"])

    def ok(self, cmd: str, timeout: Duration = 30) -> bool:
        """True when a read-only command exits 0 (False also when the node is unreachable)."""
        try:
            return self.read(cmd, timeout=timeout).ok
        except Exception:
            return False

    def run_script(self, path: str, *args: str, sudo: bool = True, timeout: Duration = 300) -> Result:
        """Run a local script file on the node (bash -s, read-only)."""
        with open(path) as f:
            script = f.read()
        cmd = "bash -s"
        if args:
            cmd = "bash -s -- " + shlex.join(args)
        return self.read(cmd, sudo=sudo, timeout=timeout, stdin=script)

    def at_boot(self, command: "str | BootCommand", at: float | None = None, tag: str = "ktest-at-boot") -> Result:
        """Run `command` once in the node's NEXT boot, at `at` seconds since boot (sh -c, as root).
        The arm file is removed and synced before the command runs, so a command that reboots or
        crashes the node cannot repeat; the run is logged with `logger -t <tag>`. Undo removes it."""
        if isinstance(command, BootCommand):
            command, at = command.command, command.at
        if at is None:
            raise ValueError("at_boot needs `at` (seconds since boot)")
        name = re.sub(r"[^a-z0-9-]", "-", tag.lower())
        unit, runner, armed = f"/etc/systemd/system/{name}.service", f"/usr/local/sbin/{name}", f"/var/lib/{name}.armed"
        runner_text = f"""#!/bin/sh
# ktest at_boot: at the uptime in line 1 of the armed file, run the command in its remaining lines - once.
f={armed}
[ -e "$f" ] || exit 0
at=$(sed -n 1p "$f"); cmd=$(sed -n '2,$p' "$f")
while [ "$(cut -d. -f1 /proc/uptime)" -lt "$at" ]; do sleep 0.5; done
rm -f "$f"; sync
logger -t {tag} "uptime ${{at}}s: $cmd"
sh -c "$cmd"
"""
        unit_text = f"""[Unit]
Description=ktest at_boot: run one command at a set uptime, once
DefaultDependencies=no
After=local-fs.target
[Service]
Type=simple
ExecStart={runner}
[Install]
WantedBy=multi-user.target
"""
        install = (f"cat > {runner} <<'KTEST_RUNNER'\n{runner_text}KTEST_RUNNER\nchmod 0755 {runner}\n"
                   f"cat > {unit} <<'KTEST_UNIT'\n{unit_text}KTEST_UNIT\n"
                   f"printf '%s\\n%s\\n' {shlex.quote(str(int(at)))} {shlex.quote(command)} > {armed}\nchmod 0600 {armed}\n"
                   f"systemctl daemon-reload\nsystemctl enable --quiet {name}.service")
        undo = f"systemctl disable --quiet {name}.service 2>/dev/null; rm -f {unit} {runner} {armed}; systemctl daemon-reload"
        return self.exec(install, undo=undo, timeout=60)

    def uptime(self) -> float:
        return float(self.read("cut -d' ' -f1 /proc/uptime", sudo=False, check=True).stdout)

    def reboot(self, timeout: Duration = "15m") -> Boot:
        """Reboot through the site's node.reboot backend. Returns only once the
        node answers with a new boot ID; raises otherwise. Running observations
        continue in the new boot from before containerd/kubelet start."""
        return Boot.from_raw(call("node.reboot", node=self.name, timeout=timeout))

    def collect(self, name: str, cmd: str, sudo: bool = True) -> None:
        """Register a read-only command whose output is saved to
        collect/<node>/<name> at the end of the run, on every exit path."""
        call("collect.register", node=self.name, name=name, cmd=cmd, sudo=sudo)

    def journal(
        self,
        units: list[str] | None = None,
        grep: str | None = None,
        group: str | None = None,
        split: float | None = None,
        boot: int = 0,
        kernel: bool = False,
        since: float | None = None,
        until: float | None = None,
        max_entries: int = 500,
    ) -> Journal:
        """Journal entries of a boot (0 = current, -1 = previous) matching the
        regexp `grep` (Python syntax), with times in seconds since that boot.
        `group` counts matches by its first capture group; `split` counts them
        before/after that time."""
        cmd = ["journalctl", "-b", str(boot), "-o", "json", "--no-pager", "--output-fields=MESSAGE,_SYSTEMD_UNIT"]
        if kernel:
            cmd.append("-k")
        for u in units or []:
            cmd += ["-u", u]
        res = self.read(shlex.join(cmd), timeout=300)
        pattern = None
        if grep:
            pattern = re.compile(grep)
        grouping = None
        if group:
            grouping = re.compile(group)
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
            if (since is not None and t < since) or (until is not None and t > until):
                continue
            if pattern and not pattern.search(msg):
                continue
            out.matched += 1
            if split is not None:
                if t <= split:
                    out.before += 1
                else:
                    out.after += 1
            if grouping:
                m = grouping.search(msg)
                if m:
                    key = m.group(0)
                    if m.groups():
                        key = m.group(1)
                    out.groups[key] = out.groups.get(key, 0) + 1
            if len(out.entries) < max_entries:
                out.entries.append(JournalEntry(t=round(t, 3), unit=e.get("_SYSTEMD_UNIT", ""), message=msg))
        return out

    def boot_timeline(self, units: list[str] | None = None, files: list[str] | None = None, processes: list[str] | None = None) -> BootTimeline:
        """Boot milestones from systemd (units started/active, failed units),
        file appearance (mtime) and the start of the oldest process per name."""
        head = self.read(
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
            props = "Id,LoadState,ActiveState,SubState,Result,NRestarts,InactiveExitTimestampMonotonic,ExecMainStartTimestampMonotonic,ActiveEnterTimestampMonotonic,InactiveEnterTimestampMonotonic"
            out = self.read(f"systemctl show -p {props} -- {shlex.join(units)}", check=True).stdout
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
        failed = self.read("systemctl list-units --state=failed --plain --no-legend --no-pager").stdout
        timeline.failed = [line.split()[0] for line in failed.splitlines() if line.strip()]
        for f in files or []:
            res = self.read(f"stat -c %Y {shlex.quote(f)}")
            timeline.files[f] = None
            if res.ok:
                timeline.files[f] = float(int(res.stdout) - btime)
        for name in processes or []:
            res = self.read(f"pid=$(pgrep -xo {shlex.quote(name)}) && awk '{{print $22}}' /proc/$pid/stat")
            timeline.processes[name] = None
            if res.ok and res.stdout.strip():
                timeline.processes[name] = int(res.stdout) / 100  # clock ticks (USER_HZ 100) to seconds
        return timeline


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
    """A list of nodes (t.nodes.filter_by_group) that can run a function on all of them at once."""

    def run[T](self, fn: Callable[[Node], T]) -> builtins.list[T]:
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
    def __init__(self, test: "Test | None" = None) -> None:
        self._test = test
        self._nodes: list[Node] | None = None
        self._inventory_data: JSON | None = None
        self._inventory_lock = threading.Lock()

    def _load(self) -> list[Node]:
        if self._nodes is None:
            self._nodes = [Node(raw, self._inventory, self._test) for raw in call("nodes.list")]
        return self._nodes

    def _inventory(self) -> JSON:
        with self._inventory_lock:  # nodes may ask from several threads at once
            if self._inventory_data is None:
                self._inventory_data = call("inventory.get")
            return self._inventory_data

    def __iter__(self) -> Iterator[Node]:
        return iter(self._load())

    def __len__(self) -> int:
        return len(self._load())

    def __getitem__(self, index: int) -> Node:
        return self._load()[index]

    def run[T](self, fn: Callable[[Node], T]) -> builtins.list[T]:
        """Call fn(node) on every node at the same time (see NodeGroup.run)."""
        return NodeGroup(self._load()).run(fn)

    def filter_by_group(self, group: str) -> NodeGroup:
        """The site's nodes in an Ansible inventory group (through child groups too), in site order."""
        inventory = self._inventory()
        if group not in inventory["groups"]:
            raise KeyError(f"no inventory group {group!r}; groups: {', '.join(sorted(inventory['groups']))}")
        if group == "all":
            return NodeGroup(n for n in self._load() if n.name in inventory["hosts"])
        return NodeGroup(n for n in self._load() if group in n.groups)

    def all(self) -> list[Node]:
        return list(self._load())

    def get(self, name: str) -> Node:
        for n in self._load():
            if n.name == name:
                return n
        raise KeyError(f"no node {name!r}; nodes: {[n.name for n in self._load()]}")

    def others(self, node: "Node | str") -> list[Node]:
        return [n for n in self._load() if n.name != _name(node)]


def _ref(api_version: str, kind: str, name: str, namespace: str | None) -> JSON:
    ref: JSON = {"api_version": api_version, "kind": kind, "name": name}
    if namespace:
        ref["namespace"] = namespace
    return ref


class K8s:
    def apply(self, manifest: str | JSON | list[JSON], undo: bool = True) -> Handle:
        """Server-side apply YAML/JSON text, a dict, or a list of dicts. Objects
        are labelled ktest.io/run=<run id> and deleted at cleanup unless undo=False
        (which is required to change objects this run did not create)."""
        if isinstance(manifest, dict):
            manifest = json.dumps(manifest)
        elif isinstance(manifest, list):
            manifest = "\n---\n".join(json.dumps(m) for m in manifest)
        raw = call("k8s.apply", manifest=manifest, undo=undo)
        handle = Handle(raw.get("undo_ids") or [])
        handle.refs = raw["refs"]
        return handle

    def apply_file(self, path: str, undo: bool = True, **variables: Any) -> Handle:
        """Apply a manifest file after substituting ${name} with the keyword arguments."""
        with open(path) as f:
            text = string.Template(f.read()).substitute(variables)
        return self.apply(text, undo=undo)

    def get(self, api_version: str, kind: str, name: str, namespace: str | None = None) -> JSON | None:
        return call("k8s.get", **_ref(api_version, kind, name, namespace))["object"]

    def list(
        self,
        api_version: str,
        kind: str,
        namespace: str | None = None,
        all_namespaces: bool = False,
        label_selector: str | None = None,
        field_selector: str | None = None,
    ) -> builtins.list[JSON]:
        return call(
            "k8s.list",
            api_version=api_version,
            kind=kind,
            namespace=namespace,
            all_namespaces=all_namespaces or None,
            label_selector=label_selector,
            field_selector=field_selector,
        )["items"]

    def pods(self, namespace: str | None = None, selector: str | None = None, node: "Node | str | None" = None, name: str | None = None) -> builtins.list[Pod]:
        """Pods by namespace (None = all), label selector, node and/or name regexp."""
        fields = None
        if node:
            fields = f"spec.nodeName={_name(node)}"
        items = self.list("v1", "Pod", namespace=namespace, all_namespaces=namespace is None, label_selector=selector, field_selector=fields)
        pods = [Pod.from_raw(i) for i in items]
        if name:
            pattern = re.compile(name)
            pods = [p for p in pods if pattern.search(p.name)]
        return pods

    def logs(self, namespace: str, pod: str, container: str | None = None, previous: bool = False, since: Duration | None = None, tail: int | None = None) -> str:
        """A container's log with RFC 3339 timestamps (previous = the last terminated instance)."""
        return str(call("k8s.logs", namespace=namespace, pod=pod, container=container, previous=previous or None, since=since, tail=tail)["text"])

    def patch(self, api_version: str, kind: str, name: str, patch: Any, namespace: str | None = None, type: str = "merge", undo_patch: Any = None) -> Handle:
        """Patch an object; undo_patch (same type) is applied at cleanup."""
        raw = call("k8s.patch", ref=_ref(api_version, kind, name, namespace), type=type, patch=patch, undo_patch=undo_patch)
        return Handle([raw.get("undo_id")])

    def delete(self, api_version: str, kind: str, name: str, namespace: str | None = None, wait: Duration = 0) -> None:
        call("k8s.delete", ref=_ref(api_version, kind, name, namespace), wait=wait)

    def rollout_restart(self, kind: str, name: str, namespace: str) -> None:
        """What `kubectl rollout restart` does: stamp the pod template so the controller rolls every pod."""
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        patch = {"spec": {"template": {"metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": stamp}}}}}
        self.patch("apps/v1", kind, name, patch, namespace=namespace, type="strategic")

    def boot_id(self, node: "Node | str") -> str:
        """The boot ID the API reports for the node (status.nodeInfo.bootID)."""
        obj = self.get("v1", "Node", _name(node)) or {}
        return str(obj.get("status", {}).get("nodeInfo", {}).get("bootID", ""))


class Ansible:
    def play(
        self,
        play: str,
        limit: "Node | str | None" = None,
        vars: JSON | None = None,
        undo_vars: JSON | None = None,
        undo_play: str | None = None,
        undo_limit: str | None = None,
        env: dict[str, str] | None = None,
    ) -> Handle:
        """Run an Ansible play (path relative to the site's ansible.project_dir).
        With undo_vars and/or undo_play, the undo play is journalled first and
        runs at cleanup, e.g. vars={"mode": "install"}, undo_vars={"mode": "uninstall"}."""
        raw = call(
            "ansible.play",
            play=play,
            limit=_optional_name(limit),
            vars=vars,
            undo_vars=undo_vars,
            undo_play=undo_play,
            undo_limit=undo_limit,
            env=env,
        )
        return Handle([raw.get("undo_id")])


@dataclass
class Segment:
    """One node's sampler data for one boot."""

    seq: int
    boot_id: str
    from_boot: bool  # started by the one-boot sampler, before containerd/kubelet
    started: float  # seconds since boot
    stopped: float
    path: str  # raw series, relative to the run dir
    summaries: dict[str, JSON]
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
        raw = call("observe.stop", id=self.id)
        for node, segments in (raw.get("nodes") or {}).items():
            self.segments[node] = [
                Segment(
                    seq=s["seq"],
                    boot_id=s.get("boot_id", ""),
                    from_boot=bool(s.get("from_boot")),
                    started=float(s.get("started", 0)),
                    stopped=float(s.get("stopped", 0)),
                    path=s.get("path", ""),
                    summaries=s.get("summaries") or {},
                    errors=s.get("errors") or {},
                )
                for s in segments
            ]

    def summary(self, sampler: str, node: "Node | str", segment: int = -1) -> JSON:
        """A sampler's summary for one segment (default: the latest boot's)."""
        segments = self.segments.get(_name(node)) or []
        if not segments:
            return {}
        return segments[segment].summaries.get(sampler, {})


class Wait:
    def __init__(self, test: "Test") -> None:
        self._t = test

    def _finish(self, what: str, raw: JSON, on_timeout: OnTimeout, check: str | None, node: "Node | str | None") -> WaitResult:
        result = WaitResult(ok=bool(raw["ok"]), elapsed=float(raw["elapsed"]), state=raw["state"])
        if check:
            self._t.check(check, result.ok, node=node, evidence={"elapsed": result.elapsed, "state": result.state})
        if not result.ok and on_timeout == "raise":
            raise WaitTimeout(what, result)
        return result

    def node_ready(self, node: "Node | str", boot_id: str | None = None, timeout: Duration = "10m", on_timeout: OnTimeout = "raise", check: str | None = None) -> WaitResult:
        """Node Ready in the API (and reporting boot_id, if given)."""
        raw = call("wait.node_ready", node=_name(node), boot_id=boot_id, timeout=timeout)
        return self._finish(f"{_name(node)} Ready", raw, on_timeout, check, node)

    def pods_settled(
        self,
        node: "Node | str",
        namespace: str | None = None,
        timeout: Duration = "10m",
        interval: Duration = "5s",
        on_timeout: OnTimeout = "raise",
        check: str | None = None,
    ) -> WaitResult:
        """Every pod on the node Running+Ready or finished, none Terminating.
        on_timeout="return" gives a falsy WaitResult instead of raising; check=<name>
        records the outcome as a check."""
        raw = call("wait.pods_settled", node=_name(node), namespace=namespace, timeout=timeout, interval=interval)
        return self._finish(f"pods settled on {_name(node)}", raw, on_timeout, check, node)

    def new_boot(self, node: "Node | str", old_boot_id: str, interval: float = 1, stopping: threading.Event | None = None) -> bool:
        """Wait until the API reports a boot ID other than old_boot_id for the node (False if `stopping` was set first)."""
        stop = stopping or threading.Event()
        while not stop.is_set():
            try:
                current = self._t.k8s.boot_id(node)
            except Exception:
                current = ""
            if current and current != old_boot_id:
                return True
            stop.wait(interval)
        return False

    def file(self, node: "Node", path: str, interval: float = 3, stopping: threading.Event | None = None) -> bool:
        """Wait until a non-empty file exists on the node (False if `stopping` was set first)."""
        stop = stopping or threading.Event()
        while not stop.is_set():
            if node.ok(f"test -s {shlex.quote(path)}"):
                return True
            stop.wait(interval)
        return False

    def until[T](self, fn: Callable[[], T], timeout: Duration = 600, interval: Duration = 5, what: str = "condition") -> T:
        """Poll fn() until it returns a truthy value; return it or raise TimeoutError."""
        deadline = time.monotonic() + seconds(timeout)
        while True:
            value = fn()
            if value:
                return value
            if time.monotonic() > deadline:
                raise TimeoutError(f"{what} not reached after {seconds(timeout):.0f}s")
            time.sleep(seconds(interval))


class Background:
    """A function running in a thread for the rest of the scenario (or until
    stop()). It is called as fn(*args, stopping=<threading.Event>); the event is
    set when it should stop. An exception in it is recorded as a run error."""

    def __init__(self, name: str, fn: Callable[..., Any], args: tuple[Any, ...]) -> None:
        self.name = name
        self.stopping = threading.Event()
        self.error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, args=(fn, args), name=name, daemon=True)
        self._thread.start()

    def _run(self, fn: Callable[..., Any], args: tuple[Any, ...]) -> None:
        try:
            fn(*args, stopping=self.stopping)
        except Cancelled:
            pass
        except BaseException as e:
            self.error = e
            text = traceback.format_exc()
            call("run.error", message=f"background {self.name}: {e}\n{text}")

    def stop(self, timeout: float = 30) -> None:
        self.stopping.set()
        self._thread.join(timeout)

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()


class Test:
    """The handle a scenario receives as `t`."""

    def __init__(self, info: JSON) -> None:
        self.run_id: str = info["run_id"]
        self.run_label: str = info["run_label"]  # value of the ktest.io/run label on objects this run created
        self.run_dir: str = info["run_dir"]
        self.params: JSON = info["params"]
        self.vars: JSON = info.get("vars") or {}  # the site file's free-form `vars:`
        self.dry_run: bool = info["dry_run"]
        self.nodes = Nodes(self)
        self.k8s = K8s()
        self.ansible = Ansible()
        self.wait = Wait(self)
        self._background: list[Background] = []
        self._notes: dict[str, list[str]] = {}
        self._notes_lock = threading.Lock()

    def node(self, name: str) -> Node:
        return self.nodes.get(name)

    def settings(self, section: str, defaults: JSON) -> JSON:
        """The site's `vars.<section>` merged over defaults (site values win)."""
        return {**defaults, **(self.vars.get(section) or {})}

    def log(self, message: object) -> None:
        call("log", message=str(message))

    def event(self, name: str, node: "Node | str | None" = None, **attrs: Any) -> None:
        call("event", name=name, node=_optional_name(node), attrs=attrs or None)

    def check(self, name: str, ok: object, severity: Severity = "fail", node: "Node | str | None" = None, evidence: Any = None) -> bool:
        """Record a named assertion. severity="warn" never fails the run. `evidence` is anything JSON-like
        that shows why; a command Result is recorded as its rc, stdout and stderr.
        Returns ok, so it can be used in conditions."""
        if isinstance(evidence, Result):
            evidence = {"rc": evidence.rc, "stdout": evidence.stdout.strip(), "stderr": evidence.stderr.strip()}
        call("check", name=name, ok=bool(ok), severity=severity, node=_optional_name(node), evidence=evidence)
        return bool(ok)

    def shell(self, cmd: str, timeout: Duration = 60, readonly: bool = False, check: bool = False, env: dict[str, str] | None = None) -> Result:
        """Run sh -c cmd here, on the machine running ktest (in the site file's directory), output
        streamed to the run log. Skipped in --dry-run unless readonly."""
        res = Result.from_raw(call("local.exec", cmd=cmd, timeout=timeout, readonly=readonly or None, env=env, stream=True))
        if check and not res.ok:
            raise CommandFailed("local", cmd, res)
        return res

    def metric(self, name: str, value: float, unit: str = "", node: "Node | str | None" = None) -> None:
        """Record a number for comparing runs (metrics.json, timeline)."""
        call("metric", name=name, value=float(value), unit=unit or None, node=_optional_name(node))

    def note(self, log: str, line: str) -> None:
        """Append a timestamped line to a side log (artifacts/<log>, written when the scenario ends)
        and to the run log."""
        stamped = f"{time.strftime('%H:%M:%S', time.gmtime())} {line}"
        with self._notes_lock:
            self._notes.setdefault(log, []).append(stamped)
        self.log(f"[{log}] {line}")

    def save_notes(self) -> None:
        with self._notes_lock:
            notes = {k: list(v) for k, v in self._notes.items()}
        for name, lines in notes.items():
            self.artifact(name, "\n".join(lines) + "\n")

    def artifact(self, name: str, content: object) -> str:
        """Save text (or JSON-able data) to artifacts/<name> in the run dir."""
        if isinstance(content, str):
            text = content
        else:
            text = json.dumps(content, indent=2, default=str)
        return str(call("artifact.write", name=name, content=text)["path"])

    def background(self, fn: Callable[..., Any], *args: Any, name: str | None = None) -> Background:
        """Run fn(*args, stopping=<threading.Event>) in a thread; it is stopped when the scenario ends."""
        bg = Background(name or getattr(fn, "__name__", "background"), fn, args)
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
        lock_file: str | None = None,
        lock_every: Duration | None = None,
        exec_every: Duration | None = None,
        cni_bin_dir: str | None = None,
        watch: list[str] | None = None,
        metrics_url: str | None = None,
    ) -> Generator[Observation]:
        """Run node samplers (xtables_lock, cni_exec, pressure, kube_proxy) for
        the block. A reboot of an observed node continues the observation in the
        new boot from before containerd/kubelet start; each boot is a segment."""
        if isinstance(nodes, list):
            names = [_name(n) for n in nodes]
        else:
            names = [_name(nodes)]
        options = {
            "lock_file": lock_file,
            "lock_every": lock_every,
            "exec_every": exec_every,
            "cni_bin_dir": cni_bin_dir,
            "watch": watch,
            "metrics_url": metrics_url,
        }
        raw = call("observe.start", nodes=names, samplers=list(samplers), max_duration=max_duration,
                   options={k: v for k, v in options.items() if v is not None})
        obs = Observation(int(raw["id"]), list(samplers))
        try:
            yield obs
        finally:
            obs.stop()

    @contextlib.contextmanager
    def step(self, name: str, node: "Node | str | None" = None) -> Generator[None]:
        """Name a phase of the scenario in the log and timeline."""
        self.log(f"== {name}")
        self.event("step.begin", node=node, step=name)
        start = time.monotonic()
        try:
            yield
        finally:
            self.event("step.end", node=node, step=name, seconds=round(time.monotonic() - start, 3))


class Action:
    """A site action: something only the site knows how to do to a node (a cold boot through
    the BMC, a reprovision), written once in one of the site's `actions:` files and called in
    any test as node.<name>(...)."""

    def __init__(self, fn: Callable[..., Any], name: str, reboots: bool, timeout: Duration) -> None:
        self.fn = fn
        self.name = name
        self.reboots = reboots
        self.timeout = timeout

    def __call__(self, t: Test, node: Node, *args: Any, **kwargs: Any) -> Any:
        if not self.reboots:
            return self.fn(t, node, *args, **kwargs)
        # A reboot like node.reboot(): the same guards, the boot ID noted before and waited on
        # after, observations carried over to the new boot.
        call("node.reboot.begin", node=node.name, via=self.name, timeout=self.timeout)
        try:
            self.fn(t, node, *args, **kwargs)
        except BaseException as e:
            with contextlib.suppress(KtestError, Cancelled):
                call("node.reboot.end", node=node.name, error=f"{type(e).__name__}: {e}")
            raise
        return Boot.from_raw(call("node.reboot.end", node=node.name))


_actions: dict[str, Action] = {}


@overload
def action[F: Callable[..., Any]](fn: F, /, *, name: str | None = None, reboots: bool = False, timeout: Duration = "15m") -> F: ...
@overload
def action[F: Callable[..., Any]](*, name: str | None = None, reboots: bool = False, timeout: Duration = "15m") -> Callable[[F], F]: ...
def action[F: Callable[..., Any]](
    fn: F | None = None, /, *, name: str | None = None, reboots: bool = False, timeout: Duration = "15m",
) -> F | Callable[[F], F]:
    """Register fn(t, node, ...) as a site action, called in a test as node.<name>(...) (name
    defaults to the function's). With reboots=True the action only issues a reboot (a power
    cycle, a reinstall); node.<name>() then returns the Boot once the node answers with a new boot
    ID, within `timeout`, like node.reboot()."""

    def register(f: F) -> F:
        key = name or getattr(f, "__name__", "")
        if not key.isidentifier():
            raise ValueError(f"site action {f!r} needs a name: action(fn, name=...)")
        if hasattr(Node, key):
            raise ValueError(f"site action {key!r} would be hidden by Node.{key}; name it differently")
        if key in _actions and _actions[key].fn is not f:
            raise ValueError(f"site action {key!r} is defined twice")
        _actions[key] = Action(f, key, reboots, timeout)
        return f

    if fn is not None:
        return register(fn)
    return register
