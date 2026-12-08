"""Samplers on a node for a few seconds, then their summaries."""

import time

from ktest import Test, scenario


@scenario(requires=["node.exec"])
def observe(t: Test) -> None:
    with t.observe("ktest-worker", "pressure", "kube_proxy", max_duration="1m") as obs:
        time.sleep(4)
    p = obs.summary("pressure", "ktest-worker")
    t.check("pressure records", p.int("records", default=0) > 0, evidence=sorted(p))
    k = obs.summary("kube_proxy", "ktest-worker")
    t.check("kube_proxy summary", "records" in k, evidence=sorted(k))
    t.log(f"segments {[(s.seq, s.from_boot, s.path, sorted(s.summaries)) for s in obs.segments['ktest-worker']]}")
