from ktest import Test
from ktest.health import recipe

CM = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "ktest-compare-probe", "namespace": "default"}}


def recreate(t: Test, problem: str) -> None:
    t.k8s.apply(CM, undo=False)


@recipe("probe ConfigMap present", fix=recreate)
def probe_present(t: Test) -> str | None:
    if t.k8s.get("v1", "ConfigMap", "ktest-compare-probe", namespace="default") is None:
        return "ConfigMap default/ktest-compare-probe is missing"
    return None


@recipe("no compare-broken marker")
def not_broken(t: Test) -> str | None:
    if t.k8s.get("v1", "ConfigMap", "ktest-compare-broken", namespace="default") is not None:
        return "ConfigMap default/ktest-compare-broken exists (no fix)"
    return None
