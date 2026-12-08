"""Tour: the node's containers as containerd sees them (crictl) next to what the Kubernetes API
says is scheduled there. Sandboxes that are not ready, containers that keep restarting, and
pods the two views disagree on. Read-only.

    python3 demos/tour_containers.py
"""

from collections import Counter

from lab import NODE, config

from ktest import KtestClient

with KtestClient(config()) as api:
    node = api.node(NODE)

    # containerd's view: crictl prints JSON; read it with the typed accessors.
    sandboxes = node.run("crictl pods -o json", check=True).json().objs("items")
    containers = node.run("crictl ps -a -o json", check=True).json().objs("containers")
    print(f"containerd: {len(sandboxes)} sandboxes "
          f"({dict(Counter(s.str('state') for s in sandboxes))}), {len(containers)} containers "
          f"({dict(Counter(c.str('state') for c in containers))})")

    # The most restarted containers: crictl's attempt counter.
    by_attempt = sorted(containers, key=lambda c: -c.int("metadata", "attempt", default=0))
    for c in by_attempt[:5]:
        print(f"  attempt {c.int('metadata', 'attempt', default=0):>4}  {c.str('state'):<18} "
              f"{c.str('labels', 'io.kubernetes.pod.namespace', default='?')}/"
              f"{c.str('labels', 'io.kubernetes.pod.name', default='?')} [{c.str('metadata', 'name')}]")

    # The API's view of the same node: typed Pods.
    pods = node.pods()
    print(f"API: {len(pods)} pods scheduled here ({dict(Counter(p.state for p in pods))})")

    # Where the two disagree, by pod UID.
    ready = {s.str("metadata", "uid") for s in sandboxes if s.str("state") == "SANDBOX_READY"}
    no_sandbox = [p for p in pods if p.running and p.uid not in ready]
    orphans = ready - {p.uid for p in pods}
    print(f"running in the API without a ready sandbox: {[p.label for p in no_sandbox] or 'none'}")
    print(f"ready sandboxes the API does not know: {len(orphans)}")
    api.check("every running pod has a ready sandbox",
              not no_sandbox,
              node=node,
              evidence=[p.label for p in no_sandbox])
