"""A scenario process that dies without reporting."""

import os

from ktest import Test, scenario


@scenario
def exit_hard(t: Test) -> None:
    t.k8s.apply({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "ktest-exit-" + t.run_id[-4:], "namespace": "default"}})
    os._exit(7)
