# ktest

ktest tests a running Kubernetes cluster: node reboots, pod scheduling,
networking, node state. A test is a short Python file. ktest records an undo
for each change that a test makes. When the test ends, ktest undoes the changes.

ktest needs three things: a kubeconfig, SSH access to the nodes, and
[uv](https://docs.astral.sh/uv/).

ktest is built on [ktest-api](https://github.com/asdf57/ktest-api), the library
for the nodes and the cluster (`Node`, `Pod`, `t.k8s`, waits, reboots, the undo
journal). A test imports `Test`, `scenario` and `param` from `ktest`, and the
platform types (`Json`, `Node`, `reboot`...) from `ktest_api`.

[DESIGN.md](DESIGN.md) is for changes to ktest itself.

## Quick start

```sh
git clone <this repo> && cd ktest
uv run ktest init --kubeconfig ~/.kube/config --ssh-user root --identity ~/.ssh/id_ed25519
uv run ktest doctor                     # checks the API and each node (SSH, sudo, clock, tools)
uv run ktest run scenarios/cluster      # the Kubernetes sanity tests
```

`ktest init` writes `site.yaml`. This file describes your cluster. To get the
nodes from an Ansible inventory, add `--from-ansible-inventory <file> --group <group>`.
The inventory names must be the Kubernetes node names.

`uv run` installs Python 3.12+, PyYAML and click into `.venv`. The node agent is a Go
binary. If Go is installed, ktest builds the agent when a node first needs it.
If Go is not installed, run `make agent` on a different machine and copy
`.cache/ktest-agent-linux-*` into `.cache/`.

### Container installation

To install ktest in a container without uv, use this command. uv downloads its own Python 3.12+ for
ktest, so an older system Python is satisfactory.

```sh
pip install --break-system-packages uv
uv tool install --with-executables-from ktest-api git+https://github.com/asdf57/ktest
```

The install also gives the `ktest-api` command (`ktest-api recover`, `ktest-api serve`).

The installed package contains `cmd/` and `scenarios/`, so the commands and the
tests work in any directory. `ktest ls` lists the tests. If a path to
`ktest run` or `ktest describe` is not in the current directory, ktest finds it
in its own `scenarios/`:

```sh
ktest ls                                # each test, with the question that it answers
ktest ls portmap                        # the tests in scenarios/portmap
ktest run scenarios/cluster --site /work/site.yaml
```

A local path has priority. Thus your own `scenarios/` directory in the current
directory replaces the tests of ktest.

### Use a temporary cluster

```sh
make kind                               # a local kind cluster with SSH, and an inventory with the groups
uv run ktest run scenarios/cluster --site .cache/kind/site.yaml
make kind-api                           # the ktest-api server with Swagger: http://127.0.0.1:8765/docs
make kind-down
```

### The tests in this repository

[scenarios/README.md](scenarios/README.md) lists the tests in `scenarios/` and
tells how to run them.

## Write a test

### A test is one Python file

This is `scenarios/examples/restart_kubelet.py`:

```python
"""Does a node recover when kubelet restarts?

Restart kubelet on the node (--set node=<name>). Then check that the node becomes Ready again and
that its pods settle. Record the time that the recovery takes.
"""

import time

from ktest import Test, param, scenario

PARAMS = {
    "node": param(str, doc="the node where kubelet restarts"),
    "restarts": param(int, 1, doc="the number of kubelet restarts"),
}


@scenario(params=PARAMS)
def restart_kubelet(t: Test, node: str, restarts: int) -> None:
    target = t.node(node)

    with t.step("the node is healthy before the test", node=target):
        t.check("pods settled before the restart", t.wait.pods_settled(target, timeout="5m"))

    for attempt in range(1, restarts + 1):
        with t.step(f"restart kubelet ({attempt} of {restarts})", node=target):
            started = time.monotonic()
            target.run("systemctl restart kubelet")
            # If the node is not Ready in time, this raises an exception, and the test stops.
            t.check("node Ready after the restart", t.wait.node_ready(target, timeout="3m"))
            # If the pods do not settle, the check fails, but the other restarts still run.
            settled = t.wait.pods_settled(target, timeout="5m", on_timeout="return")
            t.check("pods settled after the restart", settled, node=target)
            t.metric("recovery_after_kubelet_restart", time.monotonic() - started, unit="s", node=target)

    # ktest collects this when the test ends: after a pass and after a failure.
    t.collect(target, "kubelet.log", "journalctl -u kubelet -b --no-pager -n 300")
```

- **Docstring:** the question that the test answers. `ktest describe` shows it.
- **`@scenario`:** marks the function that ktest runs. `params` are values that
  you set with `--set name=value`. A param without a default is required.
- **`t`:** gives access to nodes, the cluster, waits, checks, and results.
- **`t.step`:** names a phase. The log and the timeline show the phase of a failure.
- **`t.check(name, ok)`:** an assertion. The test passes if no check fails.
- **`t.metric`:** a number to compare between runs.

Most tests do these steps: make sure that the system is healthy, make a change,
wait for the result, check it, and record numbers.

### Run a test

```sh
uv run ktest run scenarios/examples/restart_kubelet.py --set node=beelink --set restarts=2
uv run ktest describe scenarios/examples/restart_kubelet.py     # the docstring and params
uv run ktest describe scenarios/cluster                         # a JSON list: one object for each test
uv run ktest ls                                                 # all tests in scenarios/
```

`ktest run` also takes more than one file, and directories. A directory gives
each test in it and in its subdirectories: each `.py` file with a `@scenario`
function. ktest finds them without importing the files, so `lib/` code is not a
test. The order is the order of the paths; in a directory, its files come first,
then each subdirectory, sorted by name.

```sh
uv run ktest run scenarios/cluster                       # each test in scenarios/cluster
uv run ktest run scenarios/examples --set node=beelink   # node goes to each test that has it
```

Before the first test starts, ktest checks the params of all tests. If a test
needs a param that `--set` does not give, no test runs. Each test starts with a
heading, and a summary at the end gives the status of each test.

Use `--site <file>` if the site file is not `./site.yaml`. Test a new test on
a temporary cluster first (`make kind`).

### Run tests at the same time

A test does not depend on another test. Each test makes its own environment and
removes it with the undo. Thus the order of the tests has no meaning, and ktest
only decides which tests can run at the same time.

```python
@scenario(parallel=True)
def smoke(t: Test) -> None: ...
```

- `parallel=True` tells ktest that the test does not change state that another
  test can see. Examples of such state: a node, a node label, a reboot, the CNI.
  The author decides. ktest does not check it.
- The default is `parallel=False`: the test runs alone.
- In a sweep, the parallel tests run together, with at most `--jobs` runs at the
  same time (default 4). Each other test runs alone. `--jobs 1` runs one test at
  a time.
- Each run of a group is a process with its own run directory. Its output is in
  `<sweep>/<n>-<name>.out`.
- The health recipes check and fix the system before and after a group, never
  during it.

`ktest plan` shows the schedule and runs nothing. Each line is one step, in
order. A test alone on a line runs alone. The tests in `[...]` run together:

```sh
$ uv run ktest plan scenarios/cluster
cordon
[daemonset, pods, smoke]
```

### Nodes

```python
node = t.node("beelink")                # t.nodes: all nodes; t.nodes[0]: the first node
load = node.run("cat /proc/loadavg").stdout
node.run("systemctl restart kubelet")   # raises CommandFailed if the exit code is not 0
node.run("test -e /run/x", check=False).ok                # check=False: the test reads .ok or .rc
node.run("touch /run/marker", undo="rm -f /run/marker")   # the undo runs when the test ends
t.shell("./tools/flip-switch-port.sh 12")                 # on this machine; the output is in the result
```

A command result has `.ok`, `.rc`, `.stdout`, `.stderr`, `.lines()`, `.json()`
and `.json_list()`. Node commands use sudo. Use `sudo=False` to run as the SSH user.

```python
node.file("/run/flannel/subnet.env")        # the content, or None if the file does not exist
node.has_file("/etc/cni/net.d/10-flannel.conflist")
node.interfaces()                           # name, kind, vlan_id, mtu, up, addresses
node.pods()                                 # the pods on this node
node.k8s_object()                           # the Node object from the API
node.processes(r"^(portmap|ip6?tables)$")  # pid, ppid, age, comm of the matching processes
node.replace_file("/opt/cni/bin/portmap", data, mode="0755")  # atomic rename; the undo restores the original
node.replace_file("/etc/motd", b"hi\n", undo=False)           # the change stays
node.cordon()                               # no new pods on the node; the undo uncordons it
node.uncordon()
sandboxes = node.run("crictl pods -o json").json().objs("items")
sandboxes[0].str("metadata", "name")
```

`node.journal()` reads the journal entries of one boot. journalctl applies the
filters on the node. Thus only the matching entries come back:

```python
node.journal(units=["kubelet.service"], priority="0..3", since=0, until=60)  # times: seconds since boot
node.journal(identifiers=["kernel"], grep=r"(?i)link is (up|down)", since="-10m")
node.journal(fields={"_PID": "1234"}, boot=-1)                               # the previous boot
node.journal(since="2026-12-08 10:00:00", until="2026-12-08 12:30:00")        # the local time of the node
node.journal(since=datetime(2026, 12, 8, 10, tzinfo=UTC), until=end, boot=None)  # an exact time; all boots
```

JSON values are `Json` objects. Read them with `.str`, `.int`, `.float`,
`.bool`, `.obj`, `.objs`, `.strs`, `.list` and `.has`. Each method takes a path.
If the path is wrong, the method raises `JSONError`. The error gives the path.

ktest writes an undo to the journal before the change runs. Thus an undo must
also work if the change did not occur:
`! ip link show eth0.100 >/dev/null 2>&1 || ip link del eth0.100`.

To run on all nodes at the same time, give `t.nodes.run` a function:

```python
uptimes = t.nodes.run(lambda n: n.run("cut -d. -f1 /proc/uptime").stdout)
target = t.nodes.group("workers")[0]     # the first node of an inventory group, by name
port = target.hostvars["api_port"]
```

`t.nodes.run` returns the results in node order. If a function raises an
exception, `t.nodes.run` raises the first error. The error lists all failed nodes.

`groups` and `hostvars` come from the Ansible inventory in the site file
(`ansible.inventory`). ktest matches inventory hosts to nodes by name.
`t.nodes.group(name)` sorts the nodes by name. If the group has no node, the
test fails.

### The cluster

```python
t.k8s.namespace("ktest-demo")                                 # cleanup deletes it and all objects in it
t.k8s.apply({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "demo", "namespace": "ktest-demo"}})
configmap = t.k8s.get("v1", "ConfigMap", "demo", namespace="ktest-demo")  # None if it does not exist
pods = t.k8s.pods(node=node)
running = t.k8s.running_pods("default", selector="app=web")   # the same filters as pods()
t.k8s.label("v1", "Node", node.name, {"demo": "yes", "old": None})  # None removes; cleanup sets the old values
t.k8s.annotate("v1", "Node", node.name, {"demo/note": "x"})
t.k8s.patch("v1", "Node", node.name, {"spec": {"unschedulable": True}},
            undo={"spec": {"unschedulable": False}})          # any other change: give the undo patch
t.k8s.delete("v1", "Pod", "web-0", namespace="default")
t.k8s.rollout_restart("Deployment", "web", "default")
t.k8s.scale("Deployment", "web", "default", 0, undo=3)       # undo: the replicas to set at the end
```

ktest deletes applied objects when the test ends. Use `undo=False` to keep them.

### Waits

Use `t.wait`, not `time.sleep`:

```python
t.wait.node_ready(node, timeout="3m")
t.wait.pods_settled(node)    # all pods on the node are Running and Ready (or finished)
t.wait.until(lambda: node.has_file("/run/flannel/subnet.env"), timeout="10m", what="Flannel ready")
```

If the time ends, a wait raises `WaitTimeout`, and the test ends with an
error. With `on_timeout="return"`, the wait returns a false result, and the test
decides what to do. To record a wait as a check, give its result to `t.check`:
`t.check("node Ready", t.wait.node_ready(node))`. The evidence is the time and
the last state of the wait.

`t.wait.until` returns the first true value that the function returns.

A wait that takes longer than 60 s logs a "still waiting" line each 60 s (not a
wait in a background task). Give `t.wait.until` a `status` function to add the
current state to the line. ktest calls it only when it writes the line:

```python
work = lambda: t.k8s.pods("demo", selector="app=work")
t.k8s.scale("Deployment", "work", "demo", 0)
t.wait.until(lambda: not work(), timeout="10m", interval=2, what="the work pods are gone",
             status=lambda: f"{len(work())} left")
```

```
04:59:55 still waiting: the work pods are gone (62s of 600s): 98 left
05:00:57 still waiting: the work pods are gone (124s of 600s): 88 left
```

A long loop can show its progress the same way. `t.progress` gives the items
one by one, and logs the count each 60 s:

```python
for first in t.progress(range(0, 25000, 1000), what="add the Services"):
    t.k8s.apply([service(i) for i in range(first, first + 1000)])
```

```
08:21:01 in progress: add the Services (61s): 2 of 25
```

A step that takes 10 s or longer logs its duration when it ends.

### Checks and metrics

```python
t.check("sudo works", result.ok, node=node, evidence=result)
t.check("kube-proxy synced", syncs > 0, severity="warn")    # a warning never fails the test
t.metric("all_pods_running_after_reboot", seconds, unit="s", node=node)
```

Write each check name as the expected result, for example "node Ready after
the restart".

When a check fails or warns, the log shows why: the expression of `ok`, the
value of each name in it, and the evidence. Write the comparison in the
`t.check` call, as in pytest:

```python
t.check("the binary shows the correct version", version == WANTED, evidence=res)
```

```
18:02:00 check fail: the binary shows the correct version
           version == WANTED
           version = 'CNI Plugin flannel version v1.9.1 (linux/amd64) commit b380f201'
           WANTED  = 'v1.9.2'
           evidence: {"rc": 0, "stdout": "", "stderr": "CNI Plugin flannel version v1.9.1 ..."}
```

ktest reads variables, attributes (`res.rc`) and subscripts with a constant
(`counts["ready"]`). It does not call a function again: for `len(pods) == 3`,
it shows `pods`. `verdicts.json` has the values in `compared` and the full evidence.

### Evidence

```python
t.collect(node, "kubelet.log", "journalctl -u kubelet -b --no-pager")   # runs when the test ends
t.artifact("summary.json", {"pods": len(pods)})                      # writes a file now
```

Collectors also run when a test fails.

### Reboots

```python
boot = node.reboot()    # returns when the node has a new boot ID
t.wait.node_ready(node, boot_id=boot.new_boot_id)
```

A reboot is complete only when the boot ID changes. Before a reboot, ktest asks
for confirmation on the terminal. To skip the question, use `--yes` or set
`confirm_reboot: false` in the site file. ktest reboots only one node at a time.
It refuses a second reboot until `t.wait.node_ready` sees the first node again.

A reboot has three steps:

1. ktest checks the guards and reads the boot ID.
2. The reboot method starts the reboot.
3. ktest waits for a new boot ID.

The default reboot method is `Ssh`: `systemctl reboot` over SSH. Use `via=` to
select a different one:

```python
from ktest_api import reboot

node.reboot(via=reboot.Command("./bmc-cycle.sh"))   # runs on this machine, with KTEST_NODE,
                                                    # KTEST_NODE_ADDRESS and KTEST_BOOT_ID set
node.reboot(via=reboot.IloColdBoot())
```

A reboot method is a subclass of `RebootMethod`. It implements `start(node)`.
`start()` returns when the reboot is started. It raises an exception if the
reboot did not start:

```python
class PowerCycle(reboot.RebootMethod):
    def start(self, node: Node) -> None:
        shell(f"ipmitool -H {node.address}-bmc chassis power cycle")
```

`ktest_api.reboot` has the built-in reboot methods. `IpmiPowerCycle` and
`IloColdBoot` are stubs. Select the reboot method in the test, not in the site
file.

### Extensions

An extension adds methods to a node. It is a class in `ktest_api/ext/` (ktest-api) that wraps
the node:

```python
from ktest_api.ext.osb import Osb, OsbColdBoot

Osb(node).entry().lom              # the LOM address of the node, from the OSB API
node.reboot(via=OsbColdBoot())     # a cold boot through the LOM
```

`ktest_api/ext/__init__.py` and `demos/extension.py` show how to write an extension.

An extension for a custom resource, or for a product that runs on the cluster, is
one class that gets the API:

```python
class Shields:
    def __init__(self, api: Platform) -> None:
        self.api = api

    def pods(self, namespace: str | None = None) -> list[Pod]: ...
    def expect_all_protected(self, namespace: str | None = None) -> Expectation: ...

shields = Shields(t)
t.check(shields.expect_all_protected(namespace="a"))
t.wait.until(lambda: shields.expect_all_protected(namespace="a"))
```

- Each method gets the objects that it needs. The scope (the namespace, a
  selector) is a keyword of each call, not of the constructor.
- A check method (`expect_*`) returns an `Expectation`. The other methods return
  the usual objects: `Json`, `Pod`, `Node`.
- The kind, its fields and its labels are only in the class. Do not add them to
  the core `k8s` API.

`demos/crd_extension.py` makes a small CRD and shows a full extension.

### Ansible plays

```python
t.ansible.play("plays/thing.yml", limit=node, vars={"mode": "install"}, undo_vars={"mode": "uninstall"})
```

The play path is relative to `ansible.project_dir` in the site file. With
`undo_vars` or `undo_play`, the play runs again when the test ends.

### Node samplers

A sampler records node data at short intervals, for example the holder of the
iptables lock or the start of each CNI plugin. The samplers are part of
`ktest-agent`, a small program that ktest copies to the node and runs there.
Use them for data that SSH commands cannot get:

- data from early in a boot, before SSH is available
- short processes: the agent gets each process start from the kernel, and
  misses none
- data while the node is under load: the agent writes on the node, so a slow
  SSH connection loses no data

For other node data, use `node.run`, `node.file` or `node.journal`.

```python
with t.observe(node, "xtables_lock", "cni_exec", "procs") as obs:
    node.reboot()            # the samplers continue in the new boot, before containerd starts
    t.wait.pods_settled(node)
lock = obs.summary("xtables_lock", node)
t.check("no queue on the iptables lock", lock.float("max_waiters", default=0.0) <= 5, evidence=lock)
```

The samplers stop at the end of the `with` block. Then `obs.summary(sampler, node)`
gives the summary of the latest boot of the node:

| Sampler | Records | Summary fields |
|---|---|---|
| `xtables_lock` | holders and waiters of `/run/xtables.lock`, each 100 ms | `held_seconds`, `held_by_comm`, `waiting_seconds`, `max_waiters`, `max_waiters_by_comm`, `longest_hold` |
| `cni_exec` | each CNI plugin and iptables/nft process: start, end, command line, parent | `processes`, `by_program` and `by_cni_command` (count, total, p50, p90, max seconds), `by_parent`, `max_concurrent`, `max_concurrent_by_program`, `longest`, `lost_events` |
| `procs` | the number of the same processes, by program and by parent, each 100 ms | `max_count`, `max_orphaned` (parent is PID 1), `oldest`, `max_by_parent`, `last`, `peaks` (the maximum of each 5 s) |
| `pressure` | PSI for cpu, memory and io, and the load average, each 1 s | `max` |
| `kube_proxy` | the kube-proxy metrics on `:10249`, each 5 s | `syncs`, `sync_seconds`, `max_mean_sync_seconds`, `restore_failures`, `first_reachable`, `unreachable_samples` |

Each summary also has `records` and `window` (the first and last time, in
seconds since the boot). `obs.segments[node.name]` has one segment for each
boot, with the summaries of that boot and `path`, the file of the raw records
(JSON lines), relative to the run directory.
### Background tasks

A background task runs during the test, for example a loop that restarts a
Deployment. The function gets one argument, `stopping`. ktest sets this event
when the task must stop.

```python
def churn(t: Test, every: float, stopping: threading.Event) -> None:
    while not stopping.is_set():
        t.k8s.rollout_restart("Deployment", "web", "default")
        stopping.wait(every)

task = t.background("churn", lambda stopping: churn(t, 5, stopping))
...
task.stop()    # optional: the end of the test also stops it
```

Use `stopping.wait(seconds)`, not `time.sleep`. If the task raises an exception,
the test ends with an error.

To do something at a time in the next boot of a node, call `t.after_new_boot`
before the reboot:

```python
t.after_new_boot("release-flannel", node, lambda: t.k8s.patch("v1", "Node", node.name, on), delay=120)
node.reboot()
```

The task waits until the API reports a new boot ID, then waits `delay`
seconds, then runs the function.

### Network endpoints

Nodes and pods are network endpoints. `pod.run(cmd)` runs in the network
namespace of the pod, with the tools of its node.

```python
t.check(a.probe(b).count(5).run().expect_reachable())
t.check(a.probe(b).run().expect_mtu(1450))
t.check(node.tc("eth0").expect_filter("ingress", "flower", offloaded=True))
```

An `expect_*` method returns an `Expectation`: a name, a result, the node and
the evidence. It records nothing. `t.check(expectation)` records it.

See `scenarios/examples/` for more.

### Shared code

Put shared code in a `lib/` directory next to the test or in a parent
directory. ktest adds the nearest `lib/` to the import path. For an example, see
`scenarios/flannel/lib/flannel`.

### Checklist

1. The docstring states the question in one sentence.
2. The test makes sure that the system is healthy before it makes a change.
3. Each change that must not stay after the test has an undo.
4. Each wait has a timeout.
5. Each check name states the expected result.
6. The test collects the logs that you need after a failure.
7. The test does not depend on another test. It has `parallel=True` only if it
   changes no state that another test can see.
8. `make test` passes (ty, pylint and yapf).

## Use the platform from Python

ktest-api gives the same platform objects as `t`, without a test file:

```python
import ktest_api

with ktest_api.connect(
    inventory="/homelab/inventory/inventory.yaml",
    ssh_key="~/.ssh/id_ansible_mgmt",          # or one key per node: {"beelink": "..."}
) as api:
    node = api.node("beelink")
    print([i.name for i in node.interfaces()])
    node.run("sysctl -w net.ipv4.tcp_keepalive_time=600", undo="sysctl -w net.ipv4.tcp_keepalive_time=7200")
# At the end of the block, the session undoes the changes.
```

A session has the platform objects only: no checks, metrics, collectors or
observations. Those are ktest functions. A session prints nothing; pass
`out=sys.stderr` to see the log. Its undo journal is in a temporary directory.
If an undo fails, or if the process stops before the end, the session keeps
the directory. Then run `ktest-api recover <that directory>`.

ktest-api reads no site file. `connect()` takes three items: `kubeconfig`,
`inventory` (required: the nodes come from it) and `ssh_key`. See the ktest-api
README. To use a ktest site file,
ktest reads it and gives the `Site` to ktest-api:

```python
from ktest.engine.site import load

site, _ = load("site.yaml")          # the Site, and the ktest settings
with ktest_api.connect(site=site) as api:
    ...
```

The `cmd/` commands do this.

### Demos

`demos/` has short examples. Each one is a complete program that uses a ktest-api
session, not a ktest test. `report()` in `demos/lab.py` prints a result line:

| Demo | Shows |
|---|---|
| `tour_node.py` | files, sysctls, units, the API object of a node, a command on all nodes, undo |
| `tour_network.py`, `tour_containers.py` | the network state and the containers of a node (read-only) |
| `journal.py` | journal entries with filters |
| `node_report.py`, `boot_story.py` | a node report; the milestones of a boot |
| `crash_safe.py` | a crash after a change: the session still undoes the change |
| `pod_latency.py`, `network_check.py` | a change in a pod network namespace; network checks |
| `reboot.py` | one reboot, step by step |
| `reboot_methods.py` | reboot methods: a custom one, and a failed one |
| `reboot_timeline.py` | a reboot and the recovery times (`scenarios/examples/observe_reboot.py` has the samplers) |
| `extension.py` | a node extension |
| `crd_extension.py` | an extension for a custom resource: a check, its pods, a wait |
| `k8s_objects.py` | a namespace, labels, annotations and scale, with the undo |

`demos/lab.py` has the settings. Set `KTEST_SITE` and `KTEST_NODE` to use a
different cluster. ktest reads the site file and gives the `Site` to the session.

ktest-api has a demo of its HTTP server: `demos/server.sh` in ktest-api.

## Commands

Each Python file in `cmd/` is a `ktest` command. `cmd/drain_and_reboot.py` gives
`ktest drain-and-reboot`. `ktest --help` shows these commands in the section
"Custom". ktest uses [click](https://click.palletsprojects.com) for
the arguments and options. `@command` adds `--site` and `--yes`, opens a
ktest-api session (`ktest_api.connect`) and gives it to the function. When the
function ends, the session closes and runs the undo entries.

```python
# cmd/uptime.py: `ktest uptime [NODE...]`
import click
from ktest_api import Node, NodeGroup, Session
from ktest.cli import command

@command
@click.argument("nodes", nargs=-1)
def uptime(api: Session, nodes: tuple[str, ...]) -> None:
    """Show the time since the last boot of each node (default: all nodes)."""
    group = NodeGroup(api.node(n) for n in nodes) if nodes else NodeGroup(api.nodes)
    ...
```

The function must have the name of the file. `ktest --help` lists all commands.
An installed package contains `cmd/`, so the commands work in any directory.

## Results

Each run writes a run directory:

```
runs/<UTC time>-<test>-<id>/     (runs/latest is the newest run)
  log.txt            the log, with Ansible output
  verdicts.json      the status, each check, health results
  metrics.json       the values from t.metric
  timeline.jsonl     each step, check, change and undo, with a time
  collect/           cluster state and collector output
  series/            sampler records
  artifacts/         files from t.artifact
  undo.jsonl         the undo journal
  run.json  params.json  site.yaml
```

Exit codes: **0** passed, **1** a check failed, **2** error, **3** cleanup
incomplete. For 3, run `uv run ktest recover runs/<id>`. If ktest stopped
before the end of a run, this command also completes the undo.

To run tests many times and compare the metrics:

```sh
uv run ktest run scenarios/a.py scenarios/b.py --repeat 5   # order: a b a b ...
uv run ktest run ... --resume runs/sweep-<id>               # continue the sweep; runs with errors run again
uv run ktest compare runs/sweep-<id>                        # median, min and max of each metric
```

## Health recipes

Undo reverts the changes of a test. Health recipes repair other problems, for
example a cordoned node or a missing label. A recipe has a check and an
optional fix. List recipe files under `health:` in the site file.

```python
from ktest import Test
from ktest.health import recipe


def uncordon(t: Test, problem: str) -> None:
    for node in t.nodes:
        node.uncordon()


@recipe("no node is cordoned", fix=uncordon)
def nothing_cordoned(t: Test) -> str | None:
    cordoned = [n.name for n in t.nodes if (obj := n.k8s_object()) and obj.bool("spec", "unschedulable", default=False)]
    return "cordoned: " + ", ".join(cordoned) if cordoned else None
```

The check returns a description of the problem, or `None`. The check must not
change the system.

- Recipes run before each test, after a failed test, and with `uv run ktest health`.
- If a problem stays before a test, the test does not run.
- A fix runs one time. Then the check runs again. The problem is fixed only if
  the check returns `None`.
- `verdicts.json` contains the results. A sweep stops while a problem stays.

## Development

```sh
make test     # ty, pylint, yapf --diff, Go agent tests, Python tests with coverage (with runs against fake nodes)
make fmt      # formats the Python code with yapf
make agent    # builds the node agent for amd64 and arm64 into .cache/
```

ktest gets ktest-api from its git branch `main`. `uv.lock` pins a commit. To
use the newest `main`, run `uv lock --upgrade-package ktest-api --refresh-package ktest-api`. To change
ktest-api and ktest together, use a checkout of ktest-api:
`uv add --editable ../ktest-api`. Do not commit that change.

## License

MIT. See `LICENSE`.
