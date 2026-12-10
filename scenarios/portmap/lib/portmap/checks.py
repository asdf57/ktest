"""The checks of the portmap tests and their limits."""

import datetime
import json

from ktest_api import Node
from ktest import Observation, Test

from .testbed import Testbed

# The limits. On v0.8.6, the measured values are much higher. On v0.8.7, they are much lower.
MAX_PORTMAP_AT_ONCE = 10
MAX_PORTMAP_CALL = 30.0  # seconds
MAX_IPTABLES_AT_ONCE = 10
KUBELET_CNI_LIMIT = 120.0  # seconds. After this time, kubelet stops a CNI call.


def check_pileup(t: Test, node: Node, obs: Observation) -> None:
    """Check that no portmap or iptables processes pile up, and that each portmap call ends. The procs
    sampler counts the processes each 0.1 s. The cni_exec sampler records each process exactly."""
    procs = obs.summary("procs", node)
    execs = obs.summary("cni_exec", node)
    lock = obs.summary("xtables_lock", node)
    at_once = execs.obj("max_concurrent_by_program").int("portmap", default=0)
    longest = execs.obj("by_program", "portmap").float("max", default=0.0)
    by_parent = execs.obj("by_parent")
    commands = sum(by_parent.int(k) for k in by_parent if k.endswith("<-portmap"))
    counts = procs.obj("max_count")
    iptables = sum(counts.int(k) for k in counts if k.startswith(("iptables", "ip6tables")))
    orphaned = procs.obj("max_orphaned").int("portmap", default=0)
    left = procs.obj("last").int("portmap", default=0)

    t.log("the maximum number of processes in each 5 s: iptables / ip6tables / portmap")
    for peak in procs.objs("peaks"):
        c = peak.obj("count")
        t.log(f"  +{peak.float('t'):4.0f}s  {c.int('iptables', default=0)} / {c.int('ip6tables', default=0)}"
              f" / {c.int('portmap', default=0)}")
    t.log(f"CNI calls: {json.dumps(execs.obj('by_cni_command'))}")
    t.log(f"processes by parent: {json.dumps(by_parent)}")
    t.log(f"xtables lock: held by {json.dumps(lock.obj('held_by_comm'))};"
          f" maximum waiters {lock.float('max_waiters', default=0.0):.0f}")
    for name, value in (("portmap_at_once", at_once), ("iptables_commands_by_portmap", commands),
                        ("xtables_lock_max_waiters", lock.float("max_waiters", default=0.0))):
        t.metric(name, value, node=node)
    t.metric("portmap_longest_call", longest, unit="s", node=node)

    t.check(f"no more than {MAX_PORTMAP_AT_ONCE} portmap processes at the same time",
            at_once <= MAX_PORTMAP_AT_ONCE,
            node=node,
            evidence={
                "at the same time": at_once,
                "calls": execs.obj("by_cni_command")
            })
    t.check(f"each portmap call ends within {MAX_PORTMAP_CALL:.0f}s",
            longest <= MAX_PORTMAP_CALL,
            node=node,
            evidence={
                "longest": longest,
                "slowest": execs.list("longest", default=[])
            })
    t.check(f"no more than {MAX_IPTABLES_AT_ONCE} iptables and ip6tables processes at the same time",
            iptables <= MAX_IPTABLES_AT_ONCE,
            node=node,
            evidence=counts)
    t.check("no portmap process without a parent (kubelet did not stop a CNI call at its limit)",
            orphaned == 0,
            node=node,
            evidence={"maximum at the same time": orphaned})
    t.check("no portmap process is left at the end", left == 0, node=node, evidence=procs.obj("last"))


def check_errors(t: Test, testbed: Testbed, since: datetime.datetime | None, before: dict[str, int]) -> None:
    """Count the CNI errors of kubelet and containerd in the journal. Check that the DEL commands
    removed all CNI-DN and CNI-SN chains."""
    node = testbed.node
    errors = {
        f"{unit}: {text}": node.journal(units=[unit], grep=text, since=since).matched
        for unit, text in (("kubelet.service", "DeadlineExceeded"), ("kubelet.service", "failed to destroy network"),
                           ("containerd.service", "failed to destroy network"))
    }
    t.check(f"kubelet stopped no CNI call at its {KUBELET_CNI_LIMIT:.0f}s limit (no DeadlineExceeded)",
            errors["kubelet.service: DeadlineExceeded"] == 0,
            node=node,
            evidence=errors)
    after = testbed.rules()
    t.check("no CNI-DN or CNI-SN chain is left behind",
            after["CNI-DN chains"] <= before["CNI-DN chains"] and after["CNI-SN chains"] <= before["CNI-SN chains"],
            node=node,
            evidence={
                "before": before,
                "after": after
            })
