"""kube-proxy checks (iptables mode)."""

from dataclasses import dataclass

from ._api import Node, Test
from ._rpc import JSON


@dataclass(frozen=True)
class Programmed:
    ok: bool
    detail: str  # "endpoints=N chains=M"


def programmed(t: Test, node: Node, tolerance: int = 20) -> Programmed:
    """kube-proxy has programmed every Service on the node: its KUBE-SVC chains match the number of
    Endpoints that have an address. `tolerance` allows for endpoints changing while we count (churn)."""
    expected = 0
    for endpoints in t.k8s.list("v1", "Endpoints", all_namespaces=True):
        if _has_address(endpoints):
            expected += 1
    out = node.read("iptables-save -t nat | grep -c '^:KUBE-SVC-'", timeout=120).stdout.strip()
    chains = 0
    if out.isdigit():
        chains = int(out)
    ok = expected - tolerance <= chains <= expected + tolerance
    return Programmed(ok, f"endpoints={expected} chains={chains}")


def _has_address(endpoints: JSON) -> bool:
    """The first subset has a first address with an IP (what kube-proxy turns into a KUBE-SVC chain)."""
    subsets = endpoints.get("subsets") or []
    if not subsets:
        return False
    addresses = subsets[0].get("addresses") or []
    if not addresses:
        return False
    return bool(addresses[0].get("ip"))
