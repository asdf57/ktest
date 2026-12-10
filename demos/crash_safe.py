"""Change the node, then crash halfway: the session still puts everything back. The demo sets a
sysctl and makes a file in /etc on the node, and raises an exception. Then a second session shows
that both changes are undone. The session writes each undo to its state directory before the
change runs. After a kill -9, `ktest-api recover <state directory>` does the same.

    python3 demos/crash_safe.py
"""

import shlex

from lab import NODE, config, report

from ktest_api import Session, connect

SYSCTL = "net.ipv4.tcp_keepalive_time"
SYSCTL_FILE = "/proc/sys/" + SYSCTL.replace(".", "/")
FILE = "/etc/ktest-demo-marker"


def state(session: Session) -> tuple[str, bool]:
    target = session.node(NODE)
    return (target.file(SYSCTL_FILE) or "").strip(), target.has_file(FILE)


class SimulatedCrash(Exception):
    pass


with connect(config()) as api:
    original = state(api)
print(f"{NODE} before: {SYSCTL}={original[0]}, {FILE} exists={original[1]}")

try:
    with connect(config()) as api:
        node = api.node(NODE)
        node.run(f"sysctl -w {SYSCTL}=600", undo=f"sysctl -w {SYSCTL}={shlex.quote(original[0])}")
        node.run(f"echo demo > {FILE}", undo=f"rm -f {FILE}")
        print(f"{NODE} changed: {SYSCTL}={state(api)[0]}, {FILE} exists={state(api)[1]}")
        raise SimulatedCrash("something went wrong in the middle of the test")
except SimulatedCrash as e:
    print(f"crashed: {e}")

with connect(config()) as api:
    after = state(api)
    print(f"{NODE} after: {SYSCTL}={after[0]}, {FILE} exists={after[1]}")
    report("the crash left nothing behind",
           after == original,
           node=NODE,
           evidence={
               "before": list(original),
               "after": list(after)
           })
