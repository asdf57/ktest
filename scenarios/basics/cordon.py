"""Does a cordoned node take no new pods, and take them again once uncordoned?

Cordons `node` (uncordoned again at the end whatever happens), creates a pod that may only run there,
checks that it stays Pending (unschedulable), then uncordons and checks that it schedules and runs.
"""

import time

from ktest import Test, param, scenario

PAUSE = "registry.k8s.io/pause:3.10"


@scenario(params={"node": param(str, doc="the node to cordon")})
def cordon(t: Test, node: str) -> None:
    target = t.node(node)
    namespace = "ktest-cordon-" + t.run_id[-4:]
    t.k8s.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}})

    t.k8s.patch("v1", "Node", target.name, {"spec": {"unschedulable": True}}, undo={"spec": {"unschedulable": False}})
    t.k8s.apply({
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": "pinned",
            "namespace": namespace
        },
        "spec": {
            "nodeSelector": {
                "kubernetes.io/hostname": target.name
            },
            "containers": [{
                "name": "pause",
                "image": PAUSE
            }],
            "terminationGracePeriodSeconds": 0
        }
    })
    time.sleep(10)  # time for the scheduler to try
    pod = t.k8s.pods(namespace)[0]
    t.check("pod stays Pending on a cordoned node",
            pod.phase == "Pending" and not pod.node,
            evidence=pod.raw.obj("status"))

    t.k8s.patch("v1", "Node", target.name, {"spec": {"unschedulable": False}}, undo=False)
    running = t.wait.until(lambda: all(p.running for p in t.k8s.pods(namespace)),
                           timeout="2m",
                           what="pod running after uncordon",
                           on_timeout="return")
    t.check("pod runs once the node is uncordoned", running is not None, node=target)
    t.check("on that node", t.k8s.pods(namespace)[0].node == target.name, node=target)
