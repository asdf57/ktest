"""Can ktest use the site?

Each node answers over SSH, and sudo works. The API accepts an object and returns it. The test
changes nothing that stays after the run.
"""

from ktest import Json, Node, Test, scenario


def check_node(t: Test, node: Node) -> None:
    answer = node.run("uname -r", sudo=False, check=False)
    t.check("the node answers over SSH", answer.ok, node=node, evidence=answer)
    uid = node.run("id -u", check=False)
    t.check("sudo works", uid.ok and uid.stdout.strip() == "0", severity="warn", node=node, evidence=uid)
    node.collect("uname.txt", "uname -a", sudo=False)


@scenario
def smoke(t: Test) -> None:
    with t.step("each node answers over SSH"):
        t.nodes.run(lambda node: check_node(t, node))

    with t.step("the API accepts an object and returns it"):
        namespace = "ktest-smoke-" + t.run_id[-4:]
        t.k8s.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}})
        t.k8s.apply({
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": "ktest-smoke",
                "namespace": namespace
            },
            "data": {
                "hello": "world"
            },
        })
        configmap = t.k8s.get("v1", "ConfigMap", "ktest-smoke", namespace=namespace) or Json()
        t.check("the ConfigMap has its data", configmap.str("data", "hello", default="") == "world", evidence=configmap)
        labels = configmap.obj("metadata", "labels")
        t.check("the ConfigMap has the run label", labels.get("ktest.io/run") == t.run_label, evidence=labels)
