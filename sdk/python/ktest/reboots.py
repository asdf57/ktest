"""A measured reboot: wait for a settled node, reboot it, and watch it recover
with a deadline and an abort rule, logging its pod states along the way.

    watched = reboot_and_watch(t, node, ready=lambda: node_settled(t, node), settle_max=120, within=780)
    watched.expect_recovered()
"""

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ._api import Node, Test


def node_settled(t: Test, node: Node, files: list[str] | None = None) -> bool:
    """The API reports the node's current boot and the node is Ready, the given files exist and are
    non-empty on the node, and every pod on the node is Running with all containers ready."""
    cmd = "cat /proc/sys/kernel/random/boot_id"
    for path in files or []:
        cmd += f"; test -s {path} || exit 0"
    cmd += "; echo files-ok"
    try:
        answer = node.read(cmd, timeout=30)
    except Exception:
        return False
    lines = answer.stdout.split()
    if not lines or lines[-1] != "files-ok":
        return False
    status = (t.k8s.get("v1", "Node", node.name) or {}).get("status", {})
    if status.get("nodeInfo", {}).get("bootID") != lines[0]:
        return False
    ready = [c.get("status") for c in status.get("conditions", []) if c.get("type") == "Ready"]
    if ready != ["True"]:
        return False
    pods = t.k8s.pods(node=node)
    if not pods:
        return False
    return all(p.state == "Running" and p.ready for p in pods)


def pod_states(t: Test, node: Node) -> str:
    """Pod counts by state on the node, e.g. "Running=6 ContainerCreating=82"."""
    counts: dict[str, int] = {}
    for p in t.k8s.pods(node=node):
        counts[p.state] = counts.get(p.state, 0) + 1
    return " ".join(f"{state}={n}" for state, n in counts.items())


def settle(t: Test, ready: Callable[[], bool], max_wait: float, interval: float = 30) -> bool:
    """Poll ready() every `interval` s for at most `max_wait` s; True if it became ready.
    Unlike t.wait.until, running out of time is not an error: the reboot goes ahead anyway."""
    deadline = time.monotonic() + max_wait
    while time.monotonic() <= deadline:
        if ready():
            return True
        time.sleep(interval)
    return ready()


@dataclass
class Recovery:
    done_after: float | None  # seconds from the start of the watch until done() held, or None
    aborted: bool  # the abort rule ended the watch
    watched: float  # seconds watched


def watch_recovery(
    t: Test,
    node: Node,
    done: Callable[[], bool],
    within: float,
    started: float | None = None,
    abort: Callable[[], bool] | None = None,
    abort_message: str = "aborted",
    log_every: float = 30,
    interval: float = 5,
) -> Recovery:
    """Poll done() every `interval` s for `within` s, logging the node's pod states every `log_every` s.
    `started` (a time.monotonic() value, default now) is where "done after" is counted from. abort() is
    checked on every poll and ends the watch early."""
    origin = time.monotonic()
    if started is not None:
        origin = started
    end = time.monotonic() + within
    next_log = 0.0
    aborted = False
    while not done() and time.monotonic() <= end:
        if time.monotonic() >= next_log:
            t.log(f"  +{time.monotonic() - origin:.0f}s: {pod_states(t, node)}")
            next_log = time.monotonic() + log_every
        if abort is not None and abort():
            t.log(abort_message)
            aborted = True
            break
        time.sleep(interval)
    finished = done()
    watched = time.monotonic() - origin
    if finished:
        return Recovery(done_after=watched, aborted=aborted, watched=watched)
    return Recovery(done_after=None, aborted=aborted, watched=watched)


@dataclass
class MeasuredReboot:
    """One reboot and how the node recovered from it; its expect_* methods record the verdicts."""

    t: Test
    node: Node
    within: float  # the watch window, in seconds after the API reported the new boot
    what: str = "ready"  # what ready() means, for the log
    before: dict[str, Any] = field(default_factory=dict)  # what before_reboot() returned
    new_boot_id: str = ""
    recovery: Recovery | None = None
    window_end: float = 0.0  # time.monotonic() when the watch window ended (or would have)

    @property
    def recovered_after(self) -> float | None:
        """Seconds from the reboot returning until ready() held again, or None if it never did."""
        if self.recovery is None:
            return None
        return self.recovery.done_after

    @property
    def aborted(self) -> bool:
        return self.recovery is not None and self.recovery.aborted

    def expect_recovered(self, within: float | None = None, name: str | None = None) -> bool:
        """ready() held again before the watch ended. With `within`, also at most that many seconds after the
        reboot returned. (The window starts when the API reports the new boot, so the time since the reboot
        returned can be a few seconds longer than the window.)"""
        if self.t.dry_run:
            return True  # nothing was rebooted: there is nothing to judge
        after = self.recovered_after
        if within is None:
            ok = after is not None
            default = f"{self.what} before the watch ended ({self.within:.0f}s window)"
        else:
            ok = after is not None and after <= within
            default = f"{self.what} within {within:.0f}s of the reboot"
        evidence = {"after": after, "pods": pod_states(self.t, self.node)}
        return self.t.check(name or default, ok, node=self.node, evidence=evidence)

    def expect_not_aborted(self, name: str = "the abort rule did not end the watch") -> bool:
        if self.t.dry_run:
            return True
        return self.t.check(name, not self.aborted, node=self.node)


def reboot_and_watch(
    t: Test,
    node: Node,
    ready: Callable[[], bool],
    settle_max: float,
    within: float,
    what: str = "ready",
    before_reboot: Callable[[], dict[str, Any]] | None = None,
    settle_ready: Callable[[], bool] | None = None,
    abort: Callable[[], bool] | None = None,
    abort_message: str = "aborted",
    settle_interval: float = 30,
    poll_interval: float = 5,
    log_every: float = 30,
) -> MeasuredReboot:
    """Reboot a node and watch it recover, in three steps:

    1. settle: wait up to `settle_max` s (checking every `settle_interval` s) for settle_ready(), which
       defaults to ready(); then call before_reboot() and keep what it returns.
    2. reboot: through the site's backend (the boot ID must change); wait until the API reports the new boot,
       and log the node's pods, Terminating pods and schedulability.
    3. recovery: watch until ready() holds again or `within` s have passed since the API reported the boot,
       checking abort() on every poll.

    The recovery time is counted from the moment the reboot returned. `what` names what ready() means in the
    log ("<what>: N s after the reboot returned")."""
    watched = MeasuredReboot(t, node, within, what)
    with t.step("settle", node=node):
        settle(t, settle_ready or ready, max_wait=settle_max, interval=settle_interval)
        if before_reboot is not None:
            watched.before = before_reboot()
    with t.step("reboot", node=node):
        boot = node.reboot(timeout="20m")
        if t.dry_run:
            return watched
        returned = time.monotonic()
        watched.new_boot_id = boot.new_boot_id or ""
        t.wait.until(lambda: t.k8s.boot_id(node) == watched.new_boot_id, timeout=30 * 60, interval=2, what="API reports the new boot")
        t.log(f"API reports new boot after {time.monotonic() - returned:.0f}s; pods on {node.name}: {pod_states(t, node)}")
        terminating = [p for p in t.k8s.pods(node=node) if p.deleting]
        for p in terminating[:15]:  # enough to see what is stuck without flooding the log
            t.log(f"  terminating: {p.namespace}/{p.name}")
        spec = (t.k8s.get("v1", "Node", node.name) or {}).get("spec", {})
        t.log(f"node unschedulable={spec.get('unschedulable', False)}")
    with t.step("recovery", node=node):
        watched.window_end = time.monotonic() + within
        watched.recovery = watch_recovery(t, node, ready, within=within, started=returned, abort=abort,
                                          abort_message=abort_message, log_every=log_every, interval=poll_interval)
        if watched.recovery.done_after is not None:
            t.log(f"{what}: {watched.recovery.done_after:.0f}s after the reboot returned")
        else:
            t.log(f"NOT {what} when the watch ended, {watched.recovery.watched:.0f}s after the reboot returned: {pod_states(t, node)}")
    return watched
