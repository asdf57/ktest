"""Load objects of the Flannel lab (ports of gen-load.sh, gen-backend.sh,
gen-svc.sh and hostport-ds.yaml). Everything lives in namespace reboot-load."""

from ktest import JSON

NS = "reboot-load"
PAUSE = "registry.k8s.io/pause:3.10"


def _pod_spec(node: str, ports: list[JSON], host_network: bool = False) -> JSON:
    spec: JSON = {
        "nodeSelector": {"kubernetes.io/hostname": node},
        "terminationGracePeriodSeconds": 1,
        # Thousands of Services in this namespace would otherwise inject env vars (E2BIG).
        "enableServiceLinks": False,
        "containers": [{"name": "pause", "image": PAUSE, "resources": {"requests": {"cpu": "1m", "memory": "4Mi"}}, "ports": ports}],
    }
    if host_network:
        spec["hostNetwork"] = True
        spec["containers"][0].pop("ports")
    return spec


def _deployment(name: str, spec: JSON, replicas: int = 1, recreate: bool = True) -> JSON:
    dep_spec: JSON = {
        "replicas": replicas,
        "selector": {"matchLabels": {"app": name}},
        "template": {"metadata": {"labels": {"app": name}}, "spec": spec},
    }
    if recreate:
        dep_spec["strategy"] = {"type": "Recreate"}
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name, "namespace": NS}, "spec": dep_spec}


def work_load(node: str, deployments: int = 80, hostport_deployments: int = 80, prefix: str = "work") -> list[JSON]:
    """gen-load.sh: one pause pod per Deployment on the node; the first
    `hostport_deployments` get 4 unique hostPorts (portmap work on every CNI
    ADD/DEL), plus a hostNetwork control Deployment that bypasses CNI."""
    objs: list[JSON] = [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NS}},
        # gen-load.sh gives only the work Deployments strategy Recreate.
        _deployment("hostnet-control", _pod_spec(node, [], host_network=True), replicas=3, recreate=False),
    ]
    for i in range(1, deployments + 1):
        base = 20000 + i * 4
        if i <= hostport_deployments:
            ports = [
                {"containerPort": 8080, "hostPort": base},
                {"containerPort": 8443, "hostPort": base + 1},
                {"containerPort": 9080, "hostPort": base + 2},
                {"containerPort": 9090, "hostPort": base + 3},
            ]
        else:
            ports = [{"containerPort": 8080}]
        objs.append(_deployment(f"{prefix}-{i:02d}", _pod_spec(node, ports)))
    return objs


def hostport_daemonset(node: str) -> JSON:
    """hostport-ds.yaml: a DaemonSet pod with 4 hostPorts on the node (a drain does not evict it)."""
    return {
        "apiVersion": "apps/v1",
        "kind": "DaemonSet",
        "metadata": {"name": "hostport-ds", "namespace": NS},
        "spec": {
            "selector": {"matchLabels": {"app": "hostport-ds"}},
            "template": {
                "metadata": {"labels": {"app": "hostport-ds"}},
                "spec": _pod_spec(node, [
                    {"containerPort": 8080, "hostPort": 21000},
                    {"containerPort": 8443, "hostPort": 21001},
                    {"containerPort": 9080, "hostPort": 21002},
                    {"containerPort": 9090, "hostPort": 21003},
                ]),
            },
        },
    }


def backends(node: str, count: int = 80, prefix: str = "backend") -> list[JSON]:
    """gen-backend.sh: one pause pod per load-NN on another node, so every
    Service keeps a ready endpoint while the rebooted node is down."""
    objs: list[JSON] = []
    for i in range(1, count + 1):
        name = f"{prefix}-{i:02d}"
        spec = _pod_spec(node, [{"containerPort": 8080}])
        spec["tolerations"] = [
            {"key": "node-role.kubernetes.io/master", "operator": "Exists", "effect": "NoSchedule"},
            {"key": "node-role.kubernetes.io/control-plane", "operator": "Exists", "effect": "NoSchedule"},
        ]
        objs.append({
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": name, "namespace": NS, "labels": {"role": "backend"}},
            "spec": {
                "replicas": 1,
                "selector": {"matchLabels": {"role": "backend", "backend": name}},
                "template": {"metadata": {"labels": {"role": "backend", "backend": name, "app": f"load-{i:02d}"}}, "spec": spec},
            },
        })
    return objs


def services(first: int, last: int, apps: int = 80, prefix: str = "flood") -> list[JSON]:
    """gen-svc.sh: Services with 4 ports each, selecting the load-NN pods round robin."""
    return [
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": f"{prefix}-{i}", "namespace": NS},
            "spec": {
                "selector": {"app": f"load-{(i % apps) + 1:02d}"},
                "ports": [
                    {"name": "a", "port": 80, "targetPort": 8080},
                    {"name": "b", "port": 443, "targetPort": 8443},
                    {"name": "c", "port": 8080, "targetPort": 9080},
                    {"name": "d", "port": 9090, "targetPort": 9090},
                ],
            },
        }
        for i in range(first, last + 1)
    ]
