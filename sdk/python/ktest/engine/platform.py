"""The platform: the nodes (SSH), the cluster (the Kubernetes API), Ansible plays, and the undo
journal of each change. It knows nothing about tests: a caller gives it functions for the log
lines, the events and the reboot confirmation."""

import copy
import io
import json
import os
import tarfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .._api import PROGRESS_EVERY, Boot, Handle, Result, WaitResult, progress_line
from .._engine import GuardRefused, KtestError
from . import journal as undo
from .ansible import AnsibleError, Runner
from .journal import Journal, UndoAction
from .kube import Client as KubeClient
from .kube import KubeError, ListOptions, Ref, count_states, decode, format_counts
from .proc import Context, background, run_command
from .results import timestamp
from .site import Node, Site
from .ssh import Client as SSHClient
from .ssh import quote

UNDO_DELETE_WAIT = 1800.0  # seconds: an undo waits this long until a deleted object is gone

Log = Callable[[str], None]
Event = Callable[[str, str, "dict[str, Any] | None"], None]  # name, node (or ""), attributes


@dataclass
class PendingReboot:
    """A reboot between its start and the new boot ID."""
    via: str
    old: str
    requested: float  # wall clock
    deadline: float  # monotonic
    timeout: float


def is_local(path: str) -> bool:
    """A relative path that stays inside its directory."""
    if path == "" or os.path.isabs(path) or "\x00" in path:
        return False
    clean = os.path.normpath(path)
    return clean != ".." and not clean.startswith("../")


def truncate(s: str, n: int) -> str:
    return s if len(s) <= n else s[:n] + "..."


class Platform:
    """The connections to the nodes and the cluster, and the undo journal at journal_path. Its
    public methods are the calls of the SDK."""

    def __init__(self,
                 site: Site,
                 kube: KubeClient,
                 ssh: SSHClient,
                 nodes: list[Node],
                 journal_path: str,
                 label: str,
                 log: Log | None = None,
                 event: Event | None = None,
                 confirm: Callable[[str], None] | None = None) -> None:
        """label: the value of the label ktest.io/run on the objects that this platform creates (the
        owner check of the undo). confirm(node) raises GuardRefused if the reboot must not start."""
        self.site = site
        self.label = label
        self.kube = kube
        self.ssh = ssh
        self.nodes = nodes
        self.log: Log = log or (lambda line: None)
        self.event: Event = event or (lambda name, node, attrs: None)
        self.confirm = confirm or (lambda node: None)
        self.ansible = Runner(site.ansible, self.log)
        self.j = Journal(journal_path)
        self.cwd = os.path.dirname(site.path)  # where local commands (t.shell) run
        self.ctx = background()  # the context of the SDK calls (connect)
        self._lock = threading.Lock()
        self.disrupted: dict[str, bool] = {}
        self.pending_reboots: dict[str, PendingReboot] = {}
        self._inventory_once = threading.Lock()
        self._inventory: tuple[dict[str, Any] | None, Exception | None] | None = None

    def open(self, control: str) -> None:
        """Open the SSH connections to all nodes. control: a directory for their sockets."""
        self.ssh.multiplex(control)
        self.ssh.warm(self.nodes)

    def close(self) -> None:
        """Close the SSH connections."""
        self.ssh.close_masters(self.nodes)

    def undo_all(self, ctx: Context) -> int:
        """Run the undo journal. Return the number of entries that are left."""
        return self.j.run_all(ctx, self.undo, self.log)

    def node(self, name: str) -> Node:
        for n in self.nodes:
            if n.name == name:
                return n
        raise KtestError(f'unknown node "{name}"')

    def node_list(self) -> list[Node]:
        return list(self.nodes)

    def inventory(self) -> Any:
        """The node groups and vars from the Ansible inventory of the site, read on first use."""
        with self._inventory_once:
            if self._inventory is None:
                try:
                    self._inventory = (self.ansible.inventory(), None)
                except AnsibleError as e:
                    self._inventory = (None, e)
        value, err = self._inventory
        if err is not None:
            raise err
        return copy.deepcopy(value)  # a test that changes it must not change the next answer

    def exec(self,
             node: str,
             cmd: str,
             sudo: bool = True,
             timeout: float = 60,
             stdin: str | bytes | None = None,
             undo_cmd: str | None = None) -> Result:
        """Run cmd on the node. With undo_cmd, the undo is in the journal before cmd runs."""
        n = self.node(node)
        undo_id = 0
        if undo_cmd:
            undo_id = self.j.push(f"exec on {n.name}: {truncate(undo_cmd, 200)}", undo.exec_(n.name, undo_cmd, sudo))
        res = self.ssh.run(self.ctx.with_timeout(timeout), n, cmd, sudo, stdin or "")
        return Result(res.rc, res.stdout, res.stderr, res.duration, Handle([undo_id]))

    def boot_id(self, node: str) -> str:
        return self.ssh.boot_id(self.ctx.with_timeout(30), self.node(node))

    def disrupt(self, n: Node) -> None:
        """Mark a node disrupted until a wait.node_ready on it succeeds; one node at a time."""
        with self._lock:
            others = [name for name in self.disrupted if name != n.name]
            if others:
                raise GuardRefused(
                    f"reboot of {n.name} refused: {others[0]} is still disrupted (wait.node_ready on it first)")
            self.disrupted[n.name] = True

    def reboot_begin(self, node: str, via: str, timeout: float) -> None:
        """Step 1 of node.reboot(): check the guards and read the boot ID. Step 2, the start of the
        reboot, is the reboot method in the test."""
        n = self.node(node)
        seconds_left = timeout
        self.confirm(n.name)
        self.disrupt(n)
        try:
            old = self.ssh.boot_id(self.ctx.with_timeout(30), n)
        except Exception as e:
            raise KtestError(f"reading boot ID before the reboot: {e}") from None
        pending = PendingReboot(via, old, time.time(), time.monotonic() + seconds_left, seconds_left)
        self.log(f"rebooting {n.name} via {via} (boot_id {old})")
        self.event("reboot.requested", n.name, {"backend": via, "boot_id": old})
        with self._lock:
            self.pending_reboots[n.name] = pending

    def reboot_end(self, node: str, error: str = "") -> Boot:
        """Step 3: wait for a new boot ID. If the reboot method failed (error), the reboot did not start."""
        ctx = self.ctx
        n = self.node(node)
        with self._lock:
            pending = self.pending_reboots.pop(n.name, None)
        if pending is None:
            raise KtestError(f"no reboot of {n.name} was started")
        if error:
            self.event("reboot.failed", n.name, {"backend": pending.via, "error": truncate(error, 300)})
            raise KtestError(f"reboot of {n.name} via {pending.via}: {error}")
        return self.await_reboot(ctx, n, pending)

    def await_reboot(self, ctx: Context, n: Node, pending: PendingReboot) -> Boot:
        """Succeeds only when the node answers with a different boot ID."""
        issued = timestamp()
        self.event("reboot.issued", n.name, None)
        down: str | None = None
        first = True
        while True:
            if time.monotonic() > pending.deadline:
                raise KtestError(f"reboot of {n.name}: boot ID still {pending.old} after {pending.timeout:g}s"
                                 f" (down seen: {'yes' if down else 'no'})")
            # Check before the sleep: some reboot methods return only when the node is back.
            if not first:
                e = ctx.sleep(3)
                if e is not None:
                    raise KtestError(str(e))
            first = False
            try:
                bid = self.ssh.boot_id(ctx.with_timeout(15), n)
            except Exception:
                if down is None:
                    down = timestamp()
                    self.event("node.unreachable", n.name, None)
                    self.log(f"{n.name} is down")
                continue
            if bid != pending.old:
                up = timestamp()
                self.event("node.booted", n.name, {"boot_id": bid})
                self.log(f"{n.name} is back with boot_id {bid},"
                         f" {time.time() - pending.requested:.0f}s after the reboot was requested")
                return Boot(n.name, pending.old, bid, issued, down, up)

    def k8s_apply(self, manifest: str, with_undo: bool = True) -> list[int]:
        """Apply the objects in the manifest. Return the undo IDs."""
        ctx = self.ctx
        try:
            objs = decode(manifest)
        except KubeError as e:
            raise KtestError(str(e)) from None
        undo_ids: list[int] = []
        for obj in objs:
            ref = self.kube.ref_of(ctx, obj)
            if with_undo:
                owner, exists = self.kube.owner(ctx, ref)
                if exists and owner != self.label:
                    raise GuardRefused(f"{ref} already exists and was not created by this run; undo would delete it."
                                       " Pass undo=False to change it without undo")
            self.event("k8s.apply", "", {"ref": str(ref)})
            if with_undo:
                undo_ids.append(self.j.push(f"delete {ref}", undo.k8s_delete(ref.to_json())))
            self.kube.apply(ctx, obj, self.label if with_undo else "")
        return undo_ids

    def k8s_get(self, api_version: str, kind: str, name: str, namespace: str | None = None) -> dict[str, Any] | None:
        return self.kube.get(self.ctx, Ref(api_version, kind, name, namespace or ""))

    def k8s_list(self,
                 api_version: str,
                 kind: str,
                 namespace: str | None = None,
                 all_namespaces: bool = False,
                 label_selector: str | None = None,
                 field_selector: str | None = None) -> list[dict[str, Any]]:
        opts = ListOptions(api_version, kind, namespace or "", all_namespaces, label_selector or "", field_selector
                           or "")
        return self.kube.list(self.ctx, opts)

    def k8s_patch(self,
                  api_version: str,
                  kind: str,
                  name: str,
                  patch: Any,
                  namespace: str | None = None,
                  type: str = "merge",
                  undo_patch: Any = None) -> int:
        """Patch the object. Return the undo ID (0: no undo)."""
        ctx = self.ctx
        ref = Ref(api_version, kind, name, namespace or "")
        self.event("k8s.patch", "", {"ref": str(ref), "patch": patch})
        undo_id = 0
        if undo_patch is not None:
            undo_id = self.j.push(f"patch {ref} back", undo.k8s_patch(ref.to_json(), type, undo_patch))
        self.kube.patch(ctx, ref, type, patch)
        return undo_id

    def k8s_delete(self, api_version: str, kind: str, name: str, namespace: str | None = None, wait: float = 0) -> None:
        ctx = self.ctx
        ref = Ref(api_version, kind, name, namespace or "")
        self.event("k8s.delete", "", {"ref": str(ref)})
        self.kube.delete(ctx, ref, wait)

    def play(self,
             play: str,
             limit: str | None = None,
             vars: dict[str, Any] | None = None,
             undo_play: str | None = None,
             undo_limit: str | None = None,
             undo_vars: dict[str, Any] | None = None,
             env: dict[str, str] | None = None) -> int:
        """Run the play. Return the undo ID (0: no undo)."""
        ctx = self.ctx
        self.ansible.available()
        path = self.ansible.resolve(play)
        if not os.path.exists(path):
            raise KtestError(f"play {play}: {path} does not exist")
        self.event("ansible.play", limit or "", {"play": play, "vars": vars})
        undo_id = 0
        if undo_play or undo_vars is not None:
            back = undo_play or play
            back_limit = undo_limit or limit or ""
            undo_id = self.j.push(f"play {back} limit={back_limit} vars={json.dumps(undo_vars)}",
                                  undo.ansible(back, back_limit, undo_vars, env))
        self.ansible.play(ctx, play, limit or "", vars, env)
        return undo_id

    def undo_run(self, undo_id: int) -> None:
        ctx = self.ctx
        self.j.run_one(ctx, undo_id, self.undo)

    def undo(self, ctx: Context, a: UndoAction) -> None:
        """Perform one journalled undo action."""
        if a.get("k8s_delete"):
            self.kube.delete(ctx, Ref.from_json(a["k8s_delete"]), UNDO_DELETE_WAIT, self.log)
        elif a.get("k8s_patch"):
            body = a["k8s_patch"]
            self.kube.patch(ctx, Ref.from_json(body.get("ref") or {}), str(body.get("type") or ""), body.get("patch"))
        elif a.get("ansible"):
            body = a["ansible"]
            self.ansible.play(ctx, str(body.get("play") or ""), str(body.get("limit") or ""), body.get("vars"),
                              body.get("env"))
        elif a.get("exec"):
            body = a["exec"]
            n = self.node(str(body.get("node") or ""))
            res = self.ssh.run(ctx.with_timeout(300), n, str(body.get("cmd") or ""), bool(body.get("sudo")))
            if res.rc != 0:
                raise KtestError(f"rc={res.rc} {truncate(res.stderr, 500)}")
        else:
            raise KtestError("empty undo action")

    def wait_node_ready(self, node: str, timeout: float, boot_id: str | None = None) -> WaitResult:
        ctx = self.ctx
        n = self.node(node)
        start = reported = time.monotonic()
        last: Any = None
        while True:
            status = "the API does not answer"
            try:
                st = self.kube.node_status(ctx, n.name)
            except KubeError as e:
                last = str(e)
            else:
                last = st.to_json()
                if st.ready and (not boot_id or st.boot_id == boot_id):
                    with self._lock:
                        self.disrupted.pop(n.name, None)
                    self.event("node.ready", n.name, {"boot_id": st.boot_id})
                    return WaitResult(True, time.monotonic() - start, last)
                status = "Ready, old boot" if st.ready else "not Ready"
            if time.monotonic() - reported >= PROGRESS_EVERY:
                reported = time.monotonic()
                self.log(progress_line(f"{n.name} Ready", reported - start, timeout, status))
            if time.monotonic() - start > timeout:
                return WaitResult(False, time.monotonic() - start, last)
            e = ctx.sleep(2)
            if e is not None:
                raise KtestError(str(e))

    def wait_pods_settled(self, node: str, timeout: float, interval: float, namespace: str | None = None) -> WaitResult:
        ctx = self.ctx
        n = self.node(node)
        start = reported = time.monotonic()
        while True:
            state: dict[str, Any] = {}
            settled = False
            try:
                states = self.kube.pods_on_node(ctx, n.name, (namespace or ""))
            except KubeError as e:
                state["error"] = str(e)
            else:
                unsettled = [s for s in states if not s.settled]
                settled = not unsettled
                counts = count_states(states)
                state["counts"] = counts
                state["summary"] = format_counts(counts)
                state["unsettled"] = [s.to_json() for s in unsettled[:20]]
                state["pods"] = len(states)
            if settled:
                self.event("pods.settled", n.name, {"pods": state["pods"]})
                return WaitResult(True, time.monotonic() - start, state)
            if time.monotonic() - reported >= PROGRESS_EVERY:
                reported = time.monotonic()
                status = state.get("summary") or state.get("error")
                self.log(progress_line(f"pods settled on {n.name}", reported - start, timeout, status))
            if time.monotonic() - start > timeout:
                return WaitResult(False, time.monotonic() - start, state)
            e = ctx.sleep(interval)
            if e is not None:
                raise KtestError(str(e))

    def local_exec(self,
                   cmd: str,
                   timeout: float = 60,
                   env: dict[str, str] | None = None,
                   stream: bool = False) -> Result:
        """sh -c cmd on this machine, in the site file's directory. With stream, each output line
        also goes to the run log."""
        ctx = self.ctx
        self.event("local.exec", "", {"cmd": truncate(cmd, 300)})
        environ = dict(os.environ)
        environ.update(env or {})

        def to_log(line: str) -> None:
            self.log("local| " + line)

        on_line = to_log if stream else None
        done = run_command(ctx.with_timeout(timeout), ["sh", "-c", cmd], cwd=self.cwd, env=environ, on_line=on_line)
        return Result(done.rc if done.rc >= 0 else -1, done.stdout.decode(errors="replace"),
                      done.stderr.decode(errors="replace"), done.duration)

    def undo_release(self, undo_id: int) -> None:
        """Remove an undo entry and do not run it."""
        self.j.release(undo_id)

    def pull(self, node: str, remote: str, local: str, timeout: float) -> None:
        """Copy the files in a node directory here (tar over SSH)."""
        n = self.node(node)
        res = self.ssh.run(self.ctx.with_timeout(timeout), n, f"tar -C {quote(remote)} -cf - .", True)
        if res.rc != 0:
            raise KtestError(f"reading {remote} on {n.name}: rc={res.rc} {res.stderr.strip()}")
        os.makedirs(local, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(res.raw_stdout), mode="r:") as tar:
            for member in tar:
                name = os.path.normpath(member.name)
                if not member.isreg() or not is_local(name):
                    continue
                f = tar.extractfile(member)
                if f is None:
                    continue
                path = os.path.join(local, name)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as out:
                    out.write(f.read())
