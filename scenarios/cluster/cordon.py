"""Does a cordoned node get no new pods, and get them again when it is uncordoned?

Cordon the first node of the workers group. Make a pod that can run only on that node, and check
that it stays Pending. Then uncordon the node, and check that the pod runs there. The undo uncordons
the node in all cases.
"""

import time

from ktest import Test, scenario

PAUSE = "registry.k8s.io/pause:3.10"


@scenario()
def cordon(t: Test) -> None:
    target = t.nodes.group("workers")[0]
    namespace = "ktest-cordon-" + t.run_id[-4:]
    t.k8s.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}})

    with t.step("cordon the node", node=target):
        target.cordon()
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
        time.sleep(10)  # the scheduler tries in this time
        pod = t.k8s.pods(namespace)[0]
        t.check("the pod stays Pending on the cordoned node",
                pod.phase == "Pending" and not pod.node,
                evidence=pod.raw.obj("status"))

    with t.step("uncordon the node", node=target):
        target.uncordon()
        running = t.wait.until(lambda: all(p.running for p in t.k8s.pods(namespace)),
                               timeout="2m",
                               what="the pod runs after uncordon",
                               on_timeout="return")
        t.check("the pod runs after uncordon", running is not None, node=target)
        t.check("the pod runs on the uncordoned node", t.k8s.pods(namespace)[0].node == target.name, node=target)
