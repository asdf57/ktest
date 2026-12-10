"""The Kubernetes objects of the load: pause pods in a Deployment or StatefulSet, and Services."""

from ktest_api import JSON

PAUSE = "registry.k8s.io/pause:3.10"


def not_on(node: str) -> JSON:
    term: JSON = {"matchExpressions": [{"key": "kubernetes.io/hostname", "operator": "NotIn", "values": [node]}]}
    return {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [term]}}}


def pause_set(kind: str, name: str, namespace: str, replicas: int, spec: JSON) -> JSON:
    """A Deployment or StatefulSet of pause pods with the label app=<name>."""
    pod: JSON = {
        **spec,
        "terminationGracePeriodSeconds":
        1,
        # Without this setting, the Services in the namespace add too many environment variables (E2BIG).
        "enableServiceLinks":
        False,
        "containers": [{
            "name": "pause",
            "image": PAUSE,
            "ports": [{
                "containerPort": 8080
            }],
            "resources": {
                "requests": {
                    "cpu": "1m",
                    "memory": "4Mi"
                }
            },
        }],
    }
    body: JSON = {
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
            "spec": pod
        },
    }
    if kind == "StatefulSet":
        body.update({"serviceName": name, "podManagementPolicy": "Parallel"})
    return {"apiVersion": "apps/v1", "kind": kind, "metadata": {"name": name, "namespace": namespace}, "spec": body}


def service(i: int, namespace: str, backends: int) -> JSON:
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {
            "name": f"svc-{i}",
            "namespace": namespace
        },
        "spec": {
            "selector": {
                "statefulset.kubernetes.io/pod-name": f"backend-{i % backends}"
            },
            "ports": [{
                "port": 80,
                "targetPort": 8080
            }],
        },
    }
