"""Read the journal of a node with filters. journalctl applies the filters on the node, so only the
matching entries come over SSH. Read-only.

    python3 demos/journal.py
"""

import datetime

from lab import NODE, config

from ktest import KtestClient

with KtestClient(config()) as api:
    node = api.node(NODE)

    # since/until in seconds since the boot. They can also be a datetime, or a journalctl time
    # string such as "-10m" or "2026-12-08 10:00:00".
    first_minute = node.journal(units=["kubelet.service"], since=0, until=60, max_entries=5)
    print(f"kubelet, first minute of the boot: {first_minute.matched} entries")
    for e in first_minute.entries:
        print(f"  {e.t:7.2f}s  {e.message[:90]}")

    errors = node.journal(priority="0..3", since="-1h")
    print(f"errors in the last hour: {errors.matched}")

    # grep is a regular expression; group counts the entries by the first capture group.
    links = node.journal(identifiers=["kernel"], grep=r"(\S+): link (?:is|becomes) (up|down)", group=r"(\S+): link")
    print(f"link changes in this boot, by interface: {links.groups}")

    # A date range, in two forms: a datetime (exact, in any time zone) or a journalctl string.
    # boot=None reads all boots, so the range can include a reboot.
    end = datetime.datetime.now(datetime.UTC).replace(microsecond=0)  # whole seconds, as in the string
    start = end - datetime.timedelta(hours=1)
    by_datetime = node.journal(since=start, until=end, boot=None, priority="0..4")
    by_string = node.journal(since=f"{start:%Y-%m-%d %H:%M:%S} UTC",
                             until=f"{end:%Y-%m-%d %H:%M:%S} UTC",
                             boot=None,
                             priority="0..4")
    print(f"warnings in the last hour: {by_datetime.matched} (datetime), {by_string.matched} (string)")

    previous = node.journal(boot=-1, units=["kubelet.service"], priority="0..3", max_entries=3)
    print(f"kubelet errors in the previous boot: {previous.matched}")
