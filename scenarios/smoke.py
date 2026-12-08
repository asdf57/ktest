"""Smoke test: is the site usable at all?

Every node answers over SSH (and sudo works where the site uses it), and the API
accepts an object, returns it, and removes it again at cleanup. Changes nothing
that outlives the run.
"""

from ktest import Json, Node, Test, scenario


def check_node(t: Test, node: Node) -> None:
    """One node's checks. t.nodes.run calls this on every node at the same time."""
    answer = node.read("uname -r; cat /proc/sys/kernel/random/boot_id", sudo=False)
    t.check("answers over SSH", answer.ok, node=node, evidence=answer)

    whoami = node.read("id -u")
    t.check("sudo works", whoami.ok and whoami.stdout.strip() == "0", severity="warn", node=node, evidence=whoami)

    node.collect("uname.txt", "uname -a", sudo=False)


@scenario(requires=["node.exec", "cluster.apply"])
def smoke(t: Test) -> None:
    with t.step("every node answers over SSH"):
        t.nodes.run(lambda node: check_node(t, node))

    with t.step("API apply, read back, undo at cleanup"):
        namespace = "ktest-smoke-" + t.run_id[-4:]
        t.k8s.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}})
        t.k8s.apply({
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "ktest-smoke", "namespace": namespace},
            "data": {"hello": "world"},
        })

        # In --dry-run nothing was applied, so there is nothing to read back.
        if t.dry_run:
            return
        configmap = t.k8s.get("v1", "ConfigMap", "ktest-smoke", namespace=namespace) or Json()
        t.check("ConfigMap readable after apply", configmap.str("data", "hello", default="") == "world", evidence=configmap)
        labels = configmap.obj("metadata", "labels")
        t.check("object labelled with the run", labels.get("ktest.io/run") == t.run_label, evidence=labels)
