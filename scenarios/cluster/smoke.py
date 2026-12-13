"""Can ktest use the site?

Each node answers over SSH, and sudo works. The API accepts an object and returns it. The test
removes its namespace at its start and at its end.
"""

from ktest_api import Json, Node
from ktest import Test, scenario

NAMESPACE = "ktest-smoke"


def check_node(t: Test, node: Node) -> None:
    answer = node.run("uname -r", check=False)
    t.check("the node answers over SSH", answer.ok, node=node, evidence=answer)
    uid = node.run("id -u", sudo=True, check=False)
    t.check("sudo works", uid.ok and uid.stdout.strip() == "0", severity="warn", node=node, evidence=uid)
    t.collect(node, "uname.txt", "uname -a", sudo=False)


@scenario(parallel=True)
def smoke(t: Test) -> None:
    with t.step("clean up leftovers"):
        t.k8s.delete("v1", "Namespace", NAMESPACE, wait="2m")

    with t.step("each node answers over SSH"):
        t.nodes.run(lambda node: check_node(t, node))

    namespace = t.k8s.namespace(NAMESPACE)
    try:
        with t.step("the API accepts an object and returns it"):
            t.k8s.apply({
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {
                    "name": "ktest-smoke",
                    "namespace": NAMESPACE
                },
                "data": {
                    "hello": "world"
                },
            })
            configmap = t.k8s.get("v1", "ConfigMap", "ktest-smoke", namespace=NAMESPACE) or Json()
            t.check("the ConfigMap has its data",
                    configmap.str("data", "hello", default="") == "world",
                    evidence=configmap)
            labels = configmap.obj("metadata", "labels")
            t.check("ktest adds no labels", not labels, evidence=labels)
    finally:
        with t.step("cleanup"):
            namespace.undo()
