"""Write an extension for a custom resource: one class that knows the kind, its fields and its pods.

The class gets the API in its constructor. Each method gets the objects that it needs, with the
scope (here the namespace) as a keyword of the call. A check method returns an Expectation. The
other methods return the usual objects (Json, Pod). Nothing about the kind goes into the core k8s
API.

The demo makes a small CRD, Shield (demo.ktest.io/v1). Its Protected column is .status.protected.
At the end, ktest deletes the objects, the namespace and the CRD.

    python3 demos/crd_extension.py
"""

import secrets

from lab import config, report

from ktest_api import Expectation, Json, JSONInput, JSONValue, Platform, Pod, connect

API_VERSION, KIND = "demo.ktest.io/v1", "Shield"

CRD: dict[str, JSONInput] = {
    "apiVersion": "apiextensions.k8s.io/v1",
    "kind": "CustomResourceDefinition",
    "metadata": {
        "name": "shields.demo.ktest.io"
    },
    "spec": {
        "group":
        "demo.ktest.io",
        "scope":
        "Namespaced",
        "names": {
            "plural": "shields",
            "singular": "shield",
            "kind": KIND
        },
        "versions": [{
            "name":
            "v1",
            "served":
            True,
            "storage":
            True,
            "schema": {
                "openAPIV3Schema": {
                    "type": "object",
                    "properties": {
                        "status": {
                            "type": "object",
                            "properties": {
                                "protected": {
                                    "type": "boolean"
                                }
                            }
                        }
                    }
                }
            },
            "additionalPrinterColumns": [{
                "name": "Protected",
                "type": "boolean",
                "jsonPath": ".status.protected"
            }],
        }],
    },
}


class Shields:
    """The Shield objects and the pods that belong to them."""

    POD_SELECTOR = "app=shield"

    def __init__(self, api: Platform) -> None:
        self.api = api

    def objects(self, namespace: str | None = None) -> list[Json]:
        """The Shield objects of the namespace (None: all namespaces)."""
        return self.api.k8s.list(API_VERSION, KIND, namespace=namespace, all_namespaces=namespace is None)

    def pods(self, namespace: str | None = None) -> list[Pod]:
        """The Shield pods of the namespace (None: all namespaces)."""
        return self.api.k8s.pods(namespace=namespace, selector=self.POD_SELECTOR)

    def expect_all_protected(self, namespace: str | None = None) -> Expectation:
        """Each Shield is protected, and there is at least one Shield."""
        objs = self.objects(namespace)
        bad: list[JSONValue] = [
            o.str("metadata", "name") for o in objs if not o.bool("status", "protected", default=False)
        ]
        return Expectation("all shields protected",
                           bool(objs) and not bad,
                           evidence={
                               "shields": len(objs),
                               "unprotected": bad
                           })


def shield(name: str, namespace: str, protected: bool) -> dict[str, JSONInput]:
    return {
        "apiVersion": API_VERSION,
        "kind": KIND,
        "metadata": {
            "name": name,
            "namespace": namespace
        },
        "status": {
            "protected": protected
        }
    }


def established(api: Platform) -> bool:
    crd = api.k8s.get("apiextensions.k8s.io/v1", "CustomResourceDefinition", "shields.demo.ktest.io")
    conditions = crd.objs("status", "conditions") if crd is not None and crd.has("status", "conditions") else []
    return any(c.str("type") == "Established" and c.str("status") == "True" for c in conditions)


def main() -> None:
    with connect(config()) as api:
        api.k8s.apply(CRD)
        api.wait.until(lambda: established(api), timeout=60, interval=1, what="the Shield CRD is established")
        namespace = api.k8s.namespace("ktest-demo-" + secrets.token_hex(2))
        api.k8s.apply([
            shield("a", namespace, True),
            shield("b", namespace, False),
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {
                    "name": "shield",
                    "namespace": namespace
                },
                "spec": {
                    "replicas": 2,
                    "selector": {
                        "matchLabels": {
                            "app": "shield"
                        }
                    },
                    "template": {
                        "metadata": {
                            "labels": {
                                "app": "shield"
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
            },
        ])

        shields = Shields(api)
        first = shields.expect_all_protected(namespace)
        print(f"before the patch: ok={first.ok}, evidence={first.evidence}")  # b is not protected

        api.k8s.patch(API_VERSION, KIND, "b", {"status": {"protected": True}}, undo=False, namespace=namespace)
        api.wait.until(lambda: shields.expect_all_protected(namespace),
                       timeout=60,
                       interval=1,
                       what="all shields protected")
        result = shields.expect_all_protected(namespace)
        report(result.name, result.ok, evidence=result.evidence)

        api.wait.until(lambda: len([p for p in shields.pods(namespace) if p.running]) == 2,
                       timeout="3m",
                       what="2 shield pods run")
        for p in shields.pods(namespace):
            print(f"pod {p.name} runs on {p.host}")


main()
