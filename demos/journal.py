"""Read the journal of a node with filters. journalctl applies the filters on the node, so only the
matching entries come over SSH. Read-only.

    python3 demos/journal.py
"""

from lab import NODE, config

from ktest import KtestClient

with KtestClient(config()) as api:
    node = api.node(NODE)

    # Times are in seconds since boot. since/until can also be journalctl times, such as "-10m".
    first_minute = node.journal(units=["kubelet.service"], since=0, until=60, max_entries=5)
    print(f"kubelet, first minute of the boot: {first_minute.matched} entries")
    for e in first_minute.entries:
        print(f"  {e.t:7.2f}s  {e.message[:90]}")

    errors = node.journal(priority="0..3", since="-1h")
    print(f"errors in the last hour: {errors.matched}")

    # grep is a regular expression; group counts the entries by the first capture group.
    links = node.journal(identifiers=["kernel"], grep=r"(\S+): link (?:is|becomes) (up|down)", group=r"(\S+): link")
    print(f"link changes in this boot, by interface: {links.groups}")

    previous = node.journal(boot=-1, units=["kubelet.service"], priority="0..3", max_entries=3)
    print(f"kubelet errors in the previous boot: {previous.matched}")
