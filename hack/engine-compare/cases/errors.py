"""Failures the engine reports: guard refusals, bad params, a scenario exception."""

from ktest import Test, scenario
from ktest._rpc import call


def attempt(t: Test, name: str, fn) -> None:  # type: ignore[no-untyped-def]
    try:
        fn()
    except Exception as e:
        t.log(f"{name}: {type(e).__name__}: {e}")
    else:
        t.log(f"{name}: no error")


@scenario
def errors(t: Test) -> None:
    attempt(t, "guard", lambda: t.k8s.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "default"}}))
    attempt(t, "unknown node", lambda: call("node.exec", node="nope", cmd="true"))
    attempt(t, "unknown field", lambda: call("log", message="x", extra=1))
    attempt(t, "bad type", lambda: call("log", message=5))
    attempt(t, "bad duration", lambda: call("node.exec", node="ktest-worker", cmd="true", timeout="5 minutes"))
    attempt(t, "bad severity", lambda: call("check", name="x", ok=True, severity="nah"))
    attempt(t, "unknown method", lambda: call("no.such"))
    attempt(t, "artifact escape", lambda: t.artifact("../x", "y"))
    attempt(t, "bad manifest", lambda: t.k8s.apply("kind: ConfigMap"))
    attempt(t, "unknown kind", lambda: t.k8s.get("v1", "Nope", "x"))
    attempt(t, "undo unknown", lambda: call("undo.run", id=99))
    attempt(t, "reboot end", lambda: call("node.reboot.end", node="ktest-worker"))
    attempt(t, "observe bad", lambda: call("observe.start", nodes=["ktest-worker"], samplers=["nope"]))
    attempt(t, "observe stop", lambda: call("observe.stop", id=7))
    attempt(t, "missing play", lambda: t.ansible.play("plays/none.yml"))
    attempt(t, "exec timeout", lambda: t.node("ktest-worker").read("sleep 5", timeout=1))
    attempt(t, "metric no name", lambda: call("metric", name="", value=1))
    attempt(t, "action missing", lambda: t.node("ktest-worker").action("no_such_action"))
    t.k8s.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "ktest-err-" + t.run_id[-4:]}})
    raise RuntimeError("boom <after> the namespace")
