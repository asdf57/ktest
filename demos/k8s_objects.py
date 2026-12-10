"""The wrappers for core Kubernetes operations: make a namespace, set labels and annotations, and
scale a Deployment. At the end, ktest deletes the namespace and sets the old labels and
annotations again.

    python3 demos/k8s_objects.py
"""

import secrets

from lab import NODE, config

from ktest_api import Json, connect

with connect(config()) as api:
    # A namespace for this run. At the end, ktest deletes it and all objects in it.
    namespace = api.k8s.namespace("ktest-demo-" + secrets.token_hex(2))

    # Any object can go to apply() as a full manifest.
    api.k8s.apply({
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": "web",
            "namespace": namespace
        },
        "spec": {
            "replicas": 2,
            "selector": {
                "matchLabels": {
                    "app": "web"
                }
            },
            "template": {
                "metadata": {
                    "labels": {
                        "app": "web"
                    }
                },
                "spec": {
                    "containers": [{
                        "name": "pause",
                        "image": "registry.k8s.io/pause:3.10"
                    }]
                }
            },
        },
    })
    api.wait.until(lambda: len(api.k8s.running_pods(namespace, selector="app=web")) == 2,
                   timeout="3m",
                   what="2 web pods run",
                   status=lambda: f"{len(api.k8s.running_pods(namespace, selector='app=web'))} run")
    print("2 web pods run")

    # Scale to 0 and wait until the pods are gone.
    api.k8s.scale("Deployment", "web", namespace, 0)
    api.wait.until(lambda: not api.k8s.pods(namespace, selector="app=web"), timeout="3m", what="the web pods stop")
    print("the web pods are gone")

    # Labels and annotations on the node. None removes a label. At the end, ktest sets the old values again.
    api.k8s.label("v1", "Node", NODE, {"ktest-demo/role": "test"})
    api.k8s.annotate("v1", "Node", NODE, {"ktest-demo/note": "a demo ran here"})
    metadata = (api.k8s.get("v1", "Node", NODE) or Json()).obj("metadata")
    print("label:",
          metadata.obj("labels").str("ktest-demo/role"), "| annotation:",
          metadata.obj("annotations").str("ktest-demo/note"))
