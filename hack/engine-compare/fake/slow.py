"""Interrupted while it waits; its undo is slow (so a second signal aborts the cleanup)."""

import time

from ktest import Test, param, scenario


@scenario(params={"undo_sleep": param(int, 0)})
def slow(t: Test, undo_sleep: int) -> None:
    a = t.node("a")
    a.exec("true", undo=f"sleep {undo_sleep}; echo undone")
    t.k8s.apply({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "ktest-slow-" + t.run_id[-4:], "namespace": "default"}})
    t.log("waiting")
    time.sleep(60)
    t.check("never reached", True)
