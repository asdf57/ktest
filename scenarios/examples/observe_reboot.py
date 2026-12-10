"""Do the node samplers continue across a reboot?

Start the samplers and reboot the node. The samplers give one segment before the reboot and one
segment from the start of the new boot. The second segment starts before containerd and kubelet.
"""

import time

from ktest_api import Json
from ktest import Test, param, scenario

PARAMS = {"node": param(str, doc="the node to reboot")}


@scenario(params=PARAMS)
def observe_reboot(t: Test, node: str) -> None:
    target = t.node(node)
    with t.observe(target, "pressure", "kube_proxy", "xtables_lock", max_duration="30m") as obs:
        time.sleep(5)
        boot = target.reboot()
        t.check("node Ready after the reboot", t.wait.node_ready(target, boot_id=boot.new_boot_id, timeout="15m"))
        time.sleep(10)
    segments = obs.segments[node]
    t.check("there are two segments",
            len(segments) == 2,
            evidence=[(seg.seq, seg.from_boot, seg.errors) for seg in segments])
    t.check("the second segment starts early in the boot", segments[-1].from_boot, severity="warn")
    t.check("the segments have the old and the new boot ID",
            [seg.boot_id for seg in segments] == [boot.old_boot_id, boot.new_boot_id])
    for seg in segments:
        t.log(f"segment {seg.seq}: from_boot={seg.from_boot}, samplers={sorted(seg.summaries)}, "
              f"errors={sorted(seg.errors)}")
        pressure = seg.summaries.get("pressure") or Json()
        t.check(f"segment {seg.seq} has pressure records", pressure.int("records", default=0) > 0)
