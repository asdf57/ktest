"""An undo that fails until the harness allows it; recover then finishes the cleanup."""

from ktest import Test, scenario


@scenario
def undo_fail(t: Test) -> None:
    a = t.node("a")
    a.exec("true", undo="test -e $KTEST_FAKE_NODE/allow || { echo 'not allowed yet' >&2; exit 1; }")
    a.exec("true", undo="echo second undo ok")
    t.k8s.apply({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "ktest-undo-" + t.run_id[-4:], "namespace": "default"}})
    t.check("ran", True)
