"""Change the node, then crash halfway: ktest still puts everything back. Sets a sysctl and drops
a file in /etc on the node, raises an exception, and then opens a second client to show both were
restored. The undo is written to the run dir before each change runs, so a kill -9 instead of an
exception leaves `ktest recover <run dir>` able to do the same.

    python3 demos/crash_safe.py
"""

import shlex

from lab import NODE, config

from ktest import KtestClient

SYSCTL = "net.ipv4.tcp_keepalive_time"
SYSCTL_FILE = "/proc/sys/" + SYSCTL.replace(".", "/")
FILE = "/etc/ktest-demo-marker"


def state(session: KtestClient) -> tuple[str, bool]:
    target = session.node(NODE)
    return (target.file(SYSCTL_FILE) or "").strip(), target.has_file(FILE)


class SimulatedCrash(Exception):
    pass


with KtestClient(config()) as api:
    original = state(api)
print(f"{NODE} before: {SYSCTL}={original[0]}, {FILE} exists={original[1]}")

try:
    with KtestClient(config()) as api:
        node = api.node(NODE)
        node.run(f"sysctl -w {SYSCTL}=600", undo=f"sysctl -w {SYSCTL}={shlex.quote(original[0])}")
        node.run(f"echo demo > {FILE}", undo=f"rm -f {FILE}")
        print(f"{NODE} changed: {SYSCTL}={state(api)[0]}, {FILE} exists={state(api)[1]}")
        raise SimulatedCrash("something went wrong in the middle of the test")
except SimulatedCrash as e:
    print(f"crashed: {e}")

with KtestClient(config()) as api:
    after = state(api)
    print(f"{NODE} after: {SYSCTL}={after[0]}, {FILE} exists={after[1]}")
    api.check("the crash left nothing behind",
              after == original,
              node=NODE,
              evidence={
                  "before": list(original),
                  "after": list(after)
              })
