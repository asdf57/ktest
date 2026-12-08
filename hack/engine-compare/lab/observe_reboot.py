"""Samplers on a node across a reboot by the site's backend: a segment before the reboot, one from
the one-boot sampler (started before containerd and kubelet), then the node Ready again."""

import time

from ktest import Json, Test, param, scenario


@scenario(requires=["node.exec", "node.reboot"], params={"node": param(str, doc="the node to reboot")})
def observe_reboot(t: Test, node: str) -> None:
    n = t.node(node)
    with t.observe(n, "pressure", "kube_proxy", "xtables_lock", max_duration="30m") as obs:
        time.sleep(5)
        boot = n.reboot()
        t.wait.node_ready(n, boot_id=boot.new_boot_id, timeout="15m", record="Ready after the reboot")
        time.sleep(10)
    segments = obs.segments[node]
    t.check("two segments", len(segments) == 2, evidence=[(s.seq, s.from_boot, s.errors) for s in segments])
    t.check("second segment from early boot", segments[-1].from_boot, severity="warn")
    t.check("boot IDs", [s.boot_id for s in segments] == [boot.old_boot_id, boot.new_boot_id])
    for s in segments:
        t.log(f"segment {s.seq}: from_boot={s.from_boot} samplers={sorted(s.summaries)} errors={sorted(s.errors)}")
        t.check(f"segment {s.seq} pressure records", (s.summaries.get("pressure") or Json()).int("records", default=0) > 0)
