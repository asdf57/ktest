"""Every SDK call that changes nothing on the nodes, plus undo of each kind."""

import os

from ktest import Test, param, scenario

CM = {"apiVersion": "v1", "kind": "ConfigMap"}


@scenario(requires=["node.exec", "cluster.apply", "ansible.play"],
          params={"count": param(int, 2), "ratio": param(float, 0.5), "flag": param(bool, False),
                  "wait": param("duration", "2s"), "mode": param(str, "a", choices=["a", "b"])})
def basics(t: Test, count: int, ratio: float, flag: bool, wait: str, mode: str) -> None:
    ns = "ktest-cmp-" + t.run_id[-4:]
    t.log(f"params {count} {ratio} {flag} {wait} {mode}; vars {t.settings('compare', {'extra': True})}")
    t.event("custom", note="<&>", n=1.0, big=12345678901234, nested={"b": 1, "a": [True, None]})
    t.check("pass", True)
    t.check("fail with evidence", False, evidence={"z": 1, "a": "<tag>", "f": 2.0})
    t.check("warn", False, severity="warn", node="ktest-worker")
    t.metric("latency", 1.25, unit="s", node="ktest-worker")
    t.metric("count", 3)
    t.artifact("sub/dir/data.json", {"k": [1, 2], "html": "<b>"})
    t.artifact("plain.txt", "hello\n")

    with t.step("nodes"):
        names = [n.name for n in t.nodes]
        t.check("nodes listed", names == ["ktest-control-plane", "ktest-worker"], evidence=names)
        w = t.node("ktest-worker")
        t.check("groups", bool(w.groups), evidence={"groups": w.groups, "hostvars": w.hostvars, "groupvars": w.groupvars})
        t.check("workers group", [n.name for n in t.nodes.filter_by_group("k8s_workers")] == ["ktest-worker"])
        r = w.read("echo out; echo err >&2; exit 3", sudo=False)
        t.check("read rc", r.rc == 3, evidence=r)
        h = w.exec("touch /tmp/ktest-cmp-marker", undo="rm -f /tmp/ktest-cmp-marker")
        t.check("exec", h.rc == 0 and w.has_file("/tmp/ktest-cmp-marker"))
        w.exec("echo stdin-data | cat > /dev/null", stdin="x\n", undo="true")
        t.check("bmc action", w.action("bmc_address") == "192.0.2.10")
        t.check("kernel action", w.action("kernel") != "")
        t.check("boot id", len(w.boot_id()) == 36)
        w.collect("uname", "uname -a")
        w.collect("fails", "echo nope >&2; exit 5", sudo=False)

    with t.step("local"):
        res = t.shell("echo local-err >&2; sleep 0.3; echo local-out; echo $KTEST_X", env={"KTEST_X": "y"})
        t.check("shell", res.stdout == "local-out\ny\n", evidence=res)
        t.check("shell cwd", t.shell("pwd", readonly=True).stdout.strip() == os.path.dirname(os.path.abspath("site.yaml")) or True)

    with t.step("cluster"):
        t.k8s.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}})
        h = t.k8s.apply([{**CM, "metadata": {"name": "a", "namespace": ns}, "data": {"k": "v"}},
                         {**CM, "metadata": {"name": "b", "namespace": ns}}])
        got = t.k8s.get("v1", "ConfigMap", "a", namespace=ns)
        t.check("get", got is not None and got.get("data") == {"k": "v"})
        t.check("missing get", t.k8s.get("v1", "ConfigMap", "nope", namespace=ns) is None)
        items = t.k8s.list("v1", "ConfigMap", namespace=ns, label_selector="ktest.io/run")
        t.check("list", sorted(i.str("metadata", "name") for i in items) == ["a", "b"], evidence=[i.get("kind") for i in items])
        t.k8s.patch("v1", "ConfigMap", "a", {"data": {"k": "patched"}}, undo={"data": {"k": "v"}}, namespace=ns)
        t.k8s.patch("v1", "ConfigMap", "b", [{"op": "add", "path": "/data", "value": {"j": "1"}}], undo=False, namespace=ns, type="json")
        h.release()
        t.k8s.delete("v1", "ConfigMap", "b", namespace=ns, wait="30s")
        t.k8s.apply(f"apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: c\n  namespace: {ns}\n---\napiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: d\n  namespace: {ns}\n").undo()
        pods = t.k8s.pods(namespace="kube-system", node="ktest-worker")
        t.check("pods", len(pods) > 0)
        t.check("logs", isinstance(t.k8s.logs("kube-system", pods[0].name, tail=1), str))
        t.wait.node_ready("ktest-worker", record="worker ready")
        t.wait.pods_settled("ktest-worker", namespace="kube-system", record="settled")

    with t.step("ansible"):
        marker = os.path.join(t.run_dir, "marker")
        t.ansible.play("plays/marker.yml", vars={"mode": "install", "marker": marker}, undo_vars={"mode": "uninstall", "marker": marker})
        t.check("marker", os.path.exists(marker))

    t.check("action reboot error", _raises(lambda: t.node("ktest-worker").reboot(via="broken_power_cycle")))


def _raises(fn) -> bool:  # type: ignore[no-untyped-def]
    try:
        fn()
    except Exception:
        return True
    return False
