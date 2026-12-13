"""The load objects of the lab on the node, in the namespace reboot-load. They are the same as the
objects of gen-load.sh and hostport-ds.yaml."""

from ktest_api import JSON, JSONValue

NS = "reboot-load"
PAUSE = "registry.k8s.io/pause:3.10"


def _host_ports(first: int) -> list[JSONValue]:
    """Four container ports, on the host ports first to first+3."""
    return [{"containerPort": port, "hostPort": first + n} for n, port in enumerate((8080, 8443, 9080, 9090))]


def _pod_spec(node: str, ports: list[JSONValue], host_network: bool = False) -> JSON:
    container: JSON = {"name": "pause", "image": PAUSE, "resources": {"requests": {"cpu": "1m", "memory": "4Mi"}}}
    if not host_network:
        container["ports"] = ports
    spec: JSON = {
        "nodeSelector": {
            "kubernetes.io/hostname": node
        },
        "terminationGracePeriodSeconds": 1,
        # Without this setting, the thousands of Services in this namespace add too many environment
        # variables (E2BIG).
        "enableServiceLinks": False,
        "containers": [container],
    }
    if host_network:
        spec["hostNetwork"] = True
    return spec


def _deployment(name: str, spec: JSON, replicas: int = 1, recreate: bool = True) -> JSON:
    deployment_spec: JSON = {
        "replicas": replicas,
        "selector": {
            "matchLabels": {
                "app": name
            }
        },
        "template": {
            "metadata": {
                "labels": {
                    "app": name
                }
            },
            "spec": spec
        },
    }
    if recreate:
        deployment_spec["strategy"] = {"type": "Recreate"}
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": name,
            "namespace": NS
        },
        "spec": deployment_spec
    }


def work_load(node: str, deployments: int = 80, hostport_deployments: int = 80) -> list[JSON]:
    """The objects of gen-load.sh: one pause pod for each Deployment on the node. The first
    `hostport_deployments` pods get 4 unique hostPorts, so portmap works on each CNI ADD and DEL. A
    hostNetwork control Deployment does not use CNI."""
    objects: list[JSON] = [
        {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {
                "name": NS
            }
        },
        # gen-load.sh gives the strategy Recreate only to the work Deployments.
        _deployment("hostnet-control", _pod_spec(node, [], host_network=True), replicas=3, recreate=False),
    ]
    for i in range(1, deployments + 1):
        ports = _host_ports(20000 + i * 4) if i <= hostport_deployments else [{"containerPort": 8080}]
        objects.append(_deployment(f"work-{i:02d}", _pod_spec(node, ports)))
    return objects


def hostport_daemonset(node: str) -> JSON:
    """The object of hostport-ds.yaml: a DaemonSet pod with 4 hostPorts on the node. A drain does not
    evict it."""
    return {
        "apiVersion": "apps/v1",
        "kind": "DaemonSet",
        "metadata": {
            "name": "hostport-ds",
            "namespace": NS
        },
        "spec": {
            "selector": {
                "matchLabels": {
                    "app": "hostport-ds"
                }
            },
            "template": {
                "metadata": {
                    "labels": {
                        "app": "hostport-ds"
                    }
                },
                "spec": _pod_spec(node, _host_ports(21000)),
            },
        },
    }
