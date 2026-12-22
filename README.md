# ktest

ktest tests a running Kubernetes cluster: node reboots, pod scheduling,
networking, node state. A test is a short Python file. A test cleans up its own
resources: at its start and at its end. ktest does not change the site behind the
test.

ktest needs these things:

- a kubeconfig
- SSH access to the nodes
- [uv](https://docs.astral.sh/uv/)
- `ansible-inventory` (ansible-core): ktest reads the nodes from the Ansible inventory with it

ktest uses [ktest-api](https://github.com/asdf57/ktest-api), the library
for the nodes and the cluster (`Node`, `Pod`, `t.k8s`, waits, reboots).

A test imports `Test`, `scenario` and `param` from `ktest`.
It imports the platform types (`Node`, `Pod`, `NodeGroup`...) from `ktest_api`.

[DESIGN.md](DESIGN.md) is for changes to ktest itself.

## Quick start

```sh
git clone <this repo> && cd ktest
uv run ktest init --kubeconfig ~/.kube/config --from-ansible-inventory hosts.yaml \
    --ssh-user root --identity ~/.ssh/id_ed25519
uv run ktest doctor                     # checks the API and each node (SSH, sudo, clock, tools)
uv run ktest ls-inv                     # each node: Kubernetes name, inventory name, SSH address, in the cluster, groups
uv run ktest run scenarios/cluster      # the Kubernetes sanity tests
```

`ktest init` writes `site.yaml`. This file describes your cluster.

- The Ansible inventory is required.
- Its hosts are the nodes, with their addresses, users, groups and vars.
- The inventory can list a node by its Kubernetes name or by its IP address.
- ktest matches each host to its Kubernetes node.
- `--set nodes=` accepts the name or the IP address.

`uv run` installs Python 3.12+, ktest-api, PyYAML and click into `.venv`.
In a checkout, `uv run` also installs the dev group, with ansible-core.
ktest-api comes from GitHub over SSH (`git+ssh://git@github.com/asdf57/ktest-api.git`).
Thus the first `uv run` needs an SSH key for GitHub.

The node agent is a Go binary.
In a checkout, ktest builds the agent when a node first needs it, if Go is installed.
If Go is not installed, run `make agent` on a different machine.
Then copy `.cache/ktest-agent-linux-*` into `.cache/`.

### The site file

The site file configures ktest only: the cluster, SSH, the inventory and the results.
It has no settings for tests.

```yaml
kubeconfig: ~/.kube/config            # or $KUBECONFIG
kube_context: readonly                # optional: a context of the kubeconfig
ssh:
  user: keiichi                       # replaces ansible_user
  identity: ~/.ssh/id_ed25519
ansible:
  inventory: /homelab/inventory/inventory.yaml   # required: the nodes
  project_dir: /homelab                          # the base directory of ansible.play paths
results:
  dir: ./runs
```

The keys:

- `kubeconfig`: the kubeconfig. Default: `$KUBECONFIG`. Required.
- `kube_context`: a context of the kubeconfig. Default: its current-context.
- `ssh.user`: the SSH user. It replaces `ansible_user` of the inventory.
- `ssh.identity`: the SSH private key. Without it, ktest-api uses `$KTEST_SSH_KEY` if it is set, else the SSH config.
- `ssh.certificate`: the SSH certificate.
- `ssh.proxy_jump`: the SSH jump host.
- `ssh.known_hosts`: the known_hosts file.
- `ssh.strict_host_keys`: `true` checks the host keys against known_hosts. Default: no check.
- `ssh.connect_timeout`: the SSH connect timeout, in seconds.
- `ssh.options`: more `ssh -o` options, a list.
- `ansible.inventory`: the Ansible inventory. Its hosts are the nodes. Required.
- `ansible.project_dir`: the base directory of the paths of `t.ansible.play`.
- `results.dir`: the directory of the run directories. Default: `runs`.

Paths are relative to the site file.
An unknown key is an error. A key that is given twice is an error.

### Container installation

To install ktest in a container without uv, use these commands.
uv downloads its own Python 3.12+ for ktest. Thus an older system Python is sufficient.

```sh
pip install --break-system-packages uv
uv tool install git+ssh://git@github.com/asdf57/ktest.git
export PATH="$HOME/.local/bin:$PATH"
```

The installation needs an SSH key for GitHub, also with an `https://` URL for ktest.
The reason: ktest gets ktest-api over SSH.

This installation does not install ansible-core.
Install ansible-core on the machine, for `ansible-inventory`.

This package has no node agent. Thus `t.observe` fails.
For the node samplers, install a release wheel (`make wheel`).

The installed package contains `cmd/` and `scenarios/`, so the commands and the
tests work in any directory. `ktest ls` lists the tests. If a path to
`ktest run` or `ktest describe` is not in the current directory, ktest finds it
in its own `scenarios/`:

```sh
ktest ls                                # each test: its name, its file and the question that it answers
ktest ls portmap                        # the tests in scenarios/portmap
ktest ls --full                         # the name and the full path of each test
ktest run scenarios/cluster --site /work/site.yaml
ktest run cordon --site /work/site.yaml # one test, by its name
```

A local path has priority. Thus your own `scenarios/` directory in the current
directory replaces the tests of ktest.

### Use a temporary cluster

```sh
make kind                               # a local kind cluster with SSH, and an inventory with the groups
uv run ktest run scenarios/cluster --site .cache/kind/site.yaml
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
            target.systemd.restart("kubelet")
            # If the node is not Ready in time, this raises an exception, and the test stops.
            t.check("node Ready after the restart", t.wait.node_ready(target, timeout="3m"))
            # If the pods do not settle, the check fails, but the other restarts still run.
            settled = t.wait.pods_settled(target, timeout="5m", check=False)
            t.check("pods settled after the restart", settled, node=target)
            t.metric("recovery_after_kubelet_restart", time.monotonic() - started, unit="s", node=target)

    # ktest collects this when the test ends: after a pass and after a failure.
    t.collect(target, "kubelet.log", "journalctl -u kubelet -b --no-pager -n 300")
```

- **Docstring:** the question that the test answers. `ktest describe` shows it.
- **`@scenario`:** marks the function that ktest runs. `params` are values that
  you set with `--set name=value`. A param without a default is required.
- **`param(type, default, choices=, doc=)`:** a typed param.
  - The types are `int`, `float`, `bool`, `str` and `"duration"` (for example `"10m"`).
  - A bool accepts `true`, `yes`, `on`, `1`, `false`, `no`, `off` and `0`.
  - `choices` gives the permitted values.
  - A plain default is also a param: `{"loops": 0}` is `param(int, 0)`.
- **`t`:** gives access to nodes, the cluster, waits, checks, and results.
- **`t.step`:** names a phase. The log and the timeline show the phase of a failure.
- **`t.check(name, ok)`:** an assertion. The test passes if no check fails.
- **`t.metric`:** a number to compare between runs.

Most tests do these steps: clean up leftovers, make sure that the system is
healthy, make a change, wait for the result, check it, record numbers, and clean up.

### Clean up

A test is idempotent. It removes its own resources at its start and at its end.
If a run fails, stops or is killed, the next run starts by removing what is left.
ktest records no undo and adds no labels.

```python
NAMESPACE = "ktest-net"     # a fixed name from the test name: no run ID, UUID or time


@scenario()
def pod_connectivity(t: Test) -> None:
    with t.step("clean up leftovers"):
        t.k8s.delete("v1", "Namespace", NAMESPACE, wait="2m", ignore_not_found=True)  # no error if it does not exist
    namespace = t.k8s.create_namespace(NAMESPACE)
    try:
        ...                                                    # the test
    finally:
        with t.step("cleanup"):
            namespace.undo()                                   # deletes the namespace
```

- **Fixed names:** the next run must find the leftovers. Thus a name comes from
  the test name, not from the run.
- **Only its own resources:** the clean step selects by the names and the labels
  of the test.
- **Known good values:** a clean function sets the good value (a sysctl, a
  label). It uses no data from an earlier run. `node.restore_file(path, ignore_not_found=True)`
  puts back the original of a file that `node.replace_file` changed, if it is there.
- **`ignore_not_found=True`:** an action on a missing object raises `ktest_api.NotFound`. A clean
  step passes `ignore_not_found=True` to `t.k8s.delete`, `node.restore_file` and the other actions.
  Then only "not found" is skipped. Each other failure still raises.
- **`finally`:** the cleanup step runs also after an exception or the first
  Ctrl-C. Without `finally`, the cleanup runs only when the body reaches its end.
- **Handles:** a change returns a `Handle` with the old state. `handle.undo()`
  restores it. Nothing calls `undo()` unless the test calls it.
- **Check it:** run a new test two times in a row (`--repeat 2`) on a temporary
  cluster. The second run passes only if the clean steps work.

### Run a test

```sh
uv run ktest run scenarios/examples/restart_kubelet.py --set node=beelink --set restarts=2
uv run ktest describe cordon                                    # the help: the docstring and the params
uv run ktest run cordon --help                                  # the same help (also -h)
uv run ktest describe scenarios/cluster                         # the help of each test in the directory
uv run ktest describe --json scenarios/cluster                  # a JSON list: one object for each test
uv run ktest ls                                                 # all tests in scenarios/
uv run ktest run restart_kubelet --set node=beelink             # the same test, by its name
```

#### Test names

Each test has a name: the function name, or `@scenario(name="...")`.
`ktest ls` shows the names.

- If an argument of `ktest run`, `ktest plan` or `ktest describe` is not a path, it is a test name.
- ktest finds the test with that name in its own `scenarios/`.
- ktest reads the files and does not import them.
- If two tests have the name, ktest stops and names both files.

#### More than one test

`ktest run` also takes more than one file, and directories.

- A directory gives each test in it and in its subdirectories: each `.py` file with a `@scenario` function.
- ktest finds them without importing the files. Thus `lib/` code is not a test.
- The order is the order of the paths.
- In a directory, the files come first, then the subdirectories. ktest sorts them by name.

```sh
uv run ktest run scenarios/cluster                       # each test in scenarios/cluster
uv run ktest run scenarios/examples --set node=beelink   # node goes to each test that has it
```

Before the first test starts, ktest checks the params of all tests.
If a test needs a param that `--set` does not give, no test runs.
Each test starts with a heading. A summary at the end gives the status of each test.

The site file is `./site.yaml`, or `$KTEST_SITE` if it is set. Use `--site <file>` for a different file.
Test a new test on a temporary cluster first (`make kind`).

#### Stop a run

To stop a run, press Ctrl-C (SIGINT or SIGTERM):

1. The first signal stops the test at once with `Cancelled`. A command that runs
   stops. The `finally` blocks of the test run, and later calls work. Thus the
   cleanup step in a `finally` runs.
2. The second signal raises `Cancelled` again. It stops the `finally` blocks or
   the collectors.
3. The third signal stops ktest at once, with exit code 128 + the signal number.

A test that stops before its end has exit code 3 (`stopped`).
Its cleanup may not have run. The next run of the test cleans up at its start.

### Run tests at the same time

A test does not depend on another test.
Each test cleans up its own resources at its start and at its end.
Thus the order of the tests has no meaning.
ktest only decides which tests can run at the same time.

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
- On a terminal, the group has a live view, in the order of the runs. A running
  test shows its last 5 lines, and the view changes in place. An ended test
  shows one status line. When the group ends, each test shows its results.
- `ktest run --full` shows the full output of each test of a group, one test
  after the other, in order. The tests run in the background, and ktest shows a
  test after the previous test ended. Without a terminal (CI), ktest always
  works this way.

`ktest plan` shows the schedule and runs nothing. A sweep also shows it at its start.

- Each line is one step, in order.
- A test alone on a line runs alone.
- The tests in `[...]` run together.

```sh
$ uv run ktest plan scenarios/cluster
cordon
[daemonset, pods, smoke]
pod_connectivity
```

### Nodes

```python
node = t.node("beelink")                # NotFound if no node has the name; t.nodes: all nodes; t.nodes[0]: the first
load = node.run("cat /proc/loadavg").stdout
node.run("ip -br link", sudo=True)                        # raises CommandFailed if the exit code is not 0
node.systemd.restart("kubelet")                           # an SDK action: systemctl restart under sudo
node.run("test -e /run/x", check=False).ok                # check=False: the test reads .ok or .rc
t.shell("./flip-switch-port.sh 12", cwd="tools")         # on this machine, in tools/ next to the site file
t.shell("./long-job.sh", stream=True)                    # also writes each output line to the log as it comes
t.log(f"pods: {n}")                                      # a line with the time; t.log("") writes an empty line
```

A command result has `.ok`, `.rc`, `.stdout`, `.stderr`, `.lines()`, `.json()`
and `.json_list()`.

A node command runs as the SSH user. Use `sudo=True` to run it as root.
A question reads as the SSH user by default (`node.file()`, `node.has_file()`).
A question uses sudo by default only when a normal SSH user cannot read the data (`node.journal.entries()`).
An action that needs root for its own work (`node.replace_file()`) uses sudo.
The docstring tells this.

`node.file(path)` reads as the SSH user. `node.file(path, sudo=True)` reads under sudo.
It returns a `FileContent`, or `None` if the file does not exist.

ktest gives no `Limits` to ktest-api. Thus no limit applies: no read-only mode, and no kind, path or time limit.

An action raises a subclass of `ktest_api.Error` when it cannot do its work.
A question returns `None` or `False` for "not there".
The [ktest-api docs/errors.md](https://github.com/asdf57/ktest-api/blob/main/docs/errors.md)
describes the results and the exceptions.

```python
node.file("/run/flannel/subnet.env")        # a FileContent (.text, .truncated), or None if it does not exist
node.has_file("/etc/cni/net.d/10-flannel.conflist")
node.netns.interfaces()                     # name, kind, vlan_id, mtu, up, addresses
node.netns.interface("eth0")                # one interface, or None (also t.pod_netns(pod).interface)
t.k8s.pods(node=node)                       # the pods on this node
t.k8s.node(node)                            # the Node object of the API: a typed K8sNode
node.processes(r"^(portmap|ip6?tables)$")  # pid, ppid, age, comm of the matching processes
changed = node.replace_file("/opt/cni/bin/portmap", data, mode="0755")  # atomic rename; keeps the original
changed.undo()                              # puts the original back
node.restore_file("/opt/cni/bin/portmap", ignore_not_found=True)  # the same, also in a later run
cordoned = t.k8s.cordon(node)               # no new pods on the node; returns a Handle
cordoned.undo()                             # the same as t.k8s.uncordon(node)
node.cri.sandboxes(raw=True)[0].raw.get("metadata", {}).get("name")  # .raw only with raw=True
```

`node.journal.entries()` reads the journal entries of one boot. journalctl applies the
filters on the node. Thus only the matching entries come back:

```python
node.journal.entries(units=["kubelet.service"], priority="0..3", since=0, until=60)  # times: seconds since boot
node.journal.entries(identifiers=["kernel"], match=r"(?i)link is (up|down)", since="-10m")
node.journal.entries(fields={"_PID": "1234"}, boot=-1)                               # the previous boot
node.journal.entries(since="2026-12-08 10:00:00", until="2026-12-08 12:30:00")        # the local time of the node
node.journal.entries(since=datetime(2026, 12, 8, 10, tzinfo=UTC), until=end, boot=None)  # an exact time; all boots
node.journal.entries(units=["kubelet.service"], tail=100)  # journalctl sends only the newest 100 matches
len(node.journal.entries(match="RunPodSandbox").entries)    # the count of the matches
t.k8s.pods("kube-system", limit=50).truncated              # True if the API has more pods
```

Each size parameter has one name:

- `limit`: the first N items of a list (`t.k8s.pods()`, `t.k8s.list()`, `t.k8s.events()`).
- `tail`: the newest N lines or entries (`t.k8s.logs()`, `node.cri.logs()`, `node.journal.entries()`).
- `max_bytes`: at most N bytes (`t.k8s.logs()`, `node.cri.logs()`, `node.file()`).

`truncated` is True when `limit` or `max_bytes` cut the result.
`tail` selects the newest data and never sets it.

Typed classes and raw data:

- The objects that ktest-api understands are typed classes: `Pod`, `Sandbox`, `Interface` and others.
  Use their fields first.
- Raw data is a plain `dict`: `t.k8s.get()`, `t.k8s.list()`, `result.json()` and the `.raw` field of a class.
- Read raw data with `.get()`, not with `[]` chains.
- `.raw` is None unless you pass `raw=True`. Then it holds what the source sent.

A clean step must also work if the change did not occur:
`! ip link show eth0.100 >/dev/null 2>&1 || ip link del eth0.100`.

To run on all nodes at the same time, give `t.nodes.run` a function:

```python
uptimes = t.nodes.run(lambda n: n.run("cut -d. -f1 /proc/uptime").stdout)
target = t.nodes.group("workers")[0]     # the first node of an inventory group, by name
port = target.inventory.hostvars.get("api_port")
```

`t.nodes.run` returns the results in node order. If a function raises an
exception, `t.nodes.run` raises the first error. The error lists all failed nodes.

`groups` and `hostvars` come from the Ansible inventory in the site file
(`ansible.inventory`). ktest matches the inventory hosts to the nodes by the Kubernetes name or the address.

`t.nodes.group(name)` sorts the nodes by name.
If the group has no node, the group is empty.
Then `[0]` raises `IndexError`, and the test stops.

### The cluster

```python
namespace = t.k8s.create_namespace("ktest-demo")                     # returns a Handle; namespace.undo() deletes it
t.k8s.apply({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "demo", "namespace": "ktest-demo"}})
configmap = t.k8s.get("v1", "ConfigMap", "demo", namespace="ktest-demo")  # None if it does not exist
pods = t.k8s.pods(node=node)
running = t.k8s.running_pods("default", label_selector="app=web")   # the same filters as pods()
label = t.k8s.set_labels("v1", "Node", node.name, {"demo": "yes", "old": None})  # None removes; label.undo() sets the old values
t.k8s.set_annotations("v1", "Node", node.name, {"demo/note": "x"})
t.k8s.patch("v1", "Node", node.name, {"spec": {"unschedulable": True}})  # a merge patch; .undo() applies the inverse
t.k8s.delete("v1", "Pod", "web-0", namespace="default")         # NotFound if it does not exist
t.k8s.delete("v1", "Pod", "web-0", namespace="default", ignore_not_found=True)  # no error if it does not exist
t.k8s.rollout_restart("Deployment", "web", "default")
t.k8s.scale("Deployment", "web", "default", 0)                 # .undo() sets the old number of replicas
```

ktest applies the manifest as it is. It adds no labels and deletes nothing when
the test ends. Each change returns a `Handle`. `handle.undo()` restores the old
state.

### Waits

Use `t.wait`, not `time.sleep`:

```python
t.wait.node_ready(node, timeout="3m")
t.wait.pods_settled(node)    # all pods on the node are Running and Ready (or finished)
t.wait.until(lambda: node.has_file("/run/flannel/subnet.env"), timeout="10m", what="Flannel ready")
```

If the time ends, a wait raises `WaitTimeout`.
Then the test stops: its status is `stopped` (exit code 3).
With `check=False`, the wait returns a false result, and the test decides what to do.

To record a wait as a check, give its result to `t.check`:
`t.check("node Ready", t.wait.node_ready(node))`.
The evidence is the time and the last state of the wait.

`t.wait.until` returns the first true value that the function returns.

A wait that takes longer than 60 s logs a "still waiting" line each 60 s.
A wait with `stopping=` does not log this line.
Give `t.wait.until` a `status` function to add the current state to the line.
ktest calls it only when it writes the line:

```python
work = lambda: t.k8s.pods("demo", label_selector="app=work")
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
A collector command runs under sudo. `sudo=False` runs it as the SSH user.

### Reboots

```python
boot = node.reboot()    # returns when the node has a new boot ID
t.wait.node_ready(node, boot_id=boot.new_boot_id)
```

A reboot is complete only when the boot ID changes. ktest does not ask before a
reboot, and it does not check the other nodes. A test that must not have two nodes
down checks the other nodes before the reboot:

```python
down = others_not_ready(t, node)    # the test's own check: see scenarios/examples/observe_reboot.py
if not t.check("the other nodes are Ready before the reboot", not down, evidence={"down": down}):
    return
node.reboot()
```

A reboot has three steps:

1. ktest-api reads the boot ID.
2. `via()` starts the reboot. `via` is a function with no arguments. It returns
   when the reboot is started, and raises an exception if the reboot did not
   start. Without `via`, the node reboots with `systemctl reboot` over SSH.
3. ktest-api waits for a new boot ID.

Each form of a reboot:

```python
node.reboot()                                                      # systemctl reboot over SSH, under sudo (the default)
node.reboot(via=lambda: osb.cold_boot(node))                       # a client method: osb = Osb(url, cert=...)
node.reboot(via=lambda: t.shell(f"./bmc-cycle.sh {node.address}")) # a command on this machine
node.reboot(via=lambda: node.run("reboot -f", sudo=True))          # a command on the node
node.reboot(via=power_cycle)                                       # your own function: def power_cycle() -> None: ...
t.shell(f"./bmc-cycle.sh {node.address}")                          # no node.reboot(): ktest-api does not see a reboot
node.run("systemd-run --on-active=2 systemctl reboot", sudo=True)  # no node.reboot(): ktest-api does not see a reboot
```

- The last two lines reboot the node without `node.reboot()`. Then the test waits for the new
  boot itself: `t.wait.new_boot(node, old_boot_id)`.
- The log names the function of `via`. A lambda shows as `<lambda>`.
- Put the start of a reboot in the test, not in the site file.

### Clients for other systems

A client is a plain class for one system: a product on the cluster, an inventory
API, a BMC. Its constructor takes its settings. Its methods take the node or the
object. ktest-api has some, for example `ktest_api.osb`:

```python
from ktest_api import osb

o = osb.Osb("https://osb.example", cert="client.pem")
node.reboot(via=lambda: o.cold_boot(node))
```

[docs/clients.md](https://github.com/asdf57/ktest-api/blob/main/docs/clients.md)
of ktest-api tells how to write a client.
Put a client that only one family of tests uses in the `lib/` directory of that family.

### Ansible plays

```python
t.ansible.play("plays/thing.yml", limit=node, vars={"mode": "install"})
```

The play path is relative to `ansible.project_dir` in the site file. To undo a
play, run a play in the cleanup step, for example with `vars={"mode": "uninstall"}`.

### Node samplers

A sampler records node data at short intervals, for example the holder of the
iptables lock or the start of each CNI plugin. The samplers are part of
`ktest-agent`, a small program that ktest copies to the node and runs there.

Use a sampler for data that SSH commands cannot get:

- data from early in a boot, before SSH is available
- short processes: with the kernel proc connector, the agent gets each process start from the kernel
- data while the node is under load: the agent writes on the node, so a slow SSH connection loses no data

For other node data, use `node.run`, `node.file` or `node.journal`.

```python
with t.observe(node, "xtables_lock", "cni_exec", "procs") as obs:
    node.reboot()            # the samplers continue in the new boot, before containerd starts
    t.ansible.play("plays/update.yml", limit=node)   # also a reboot from a play or a crash
    t.wait.pods_settled(node)
lock = obs.summary("xtables_lock", node)
t.check("no queue on the iptables lock", lock.max_waiters <= 5, evidence=lock)
```

#### How it works

At the start of the `with` block, the observer does these steps on each node:

1. It removes the units and the files of an earlier run of the test.
2. It copies the agent to `/var/lib/ktest/<test name>/` (on disk, not on a tmpfs).
3. It installs a systemd unit for the observation and enables it.
4. The unit starts the samplers now.

During the block:

1. The unit starts the samplers again early in each next boot, before containerd and kubelet.
2. The samplers write one directory for each boot ID.

A reboot from any source (the test, an Ansible play, a crash) continues the observation.
A reboot does not need to tell the observer.

At the end of the block, the observer does these steps on each node:

1. It disables the unit and removes it.
2. It pulls the directories into the run directory.
3. It removes the files from the node.
4. It reads the summary of each sampler. Each boot is a segment.

#### Samplers

| Sampler | Records | Interval | Needs |
|---|---|---|---|
| `xtables_lock` | the holders and the waiters of `/run/xtables.lock`, from `/proc/locks` | 100 ms | the lock file (until it exists, the records have `absent`) |
| `cni_exec` | each CNI plugin and iptables/nft process: start, end, command line, parent | each process | the kernel proc connector; else a `/proc` scan each 50 ms (as in kind) |
| `procs` | the number of the same processes, by program and by parent | 100 ms | `/proc` |
| `pressure` | PSI for cpu, memory and io, and the load average | 1 s | PSI in the kernel (`/proc/pressure`) |
| `kube_proxy` | the kube-proxy metrics on `127.0.0.1:10249` | 5 s | kube-proxy on the node |

The samplers run as root.
The `xtables_lock`, `procs` and `kube_proxy` samplers write a record when the data changes.
They also write a record at least once a second (`kube_proxy`: once a minute).

The proc connector exists only in the initial network namespace.
In other namespaces, `cni_exec` scans `/proc`.
A scan finds each process that runs its program at the time of a scan.
Thus a scan can miss a process that runs for less than 50 ms.
The start of a record is the fork time of the process, and its end is a multiple of 50 ms.

#### Summary fields

`obs.summary(sampler, node)` gives the summary of the latest boot of the node.
The summary is a typed class. The class depends on the sampler:

| Sampler | Class |
|---|---|
| `xtables_lock` | `LockSummary` |
| `cni_exec` | `CniExecSummary` |
| `procs` | `ProcsSummary` |
| `pressure` | `PressureSummary` |
| `kube_proxy` | `KubeProxySummary` |

Import the classes from `ktest`.
Each class has these fields:

- `records`: the number of records
- `window`: a `Window` with `start` and `end`, the first and the last time, in seconds since the boot
- `raw`: the summary as a dict

If there is no data, the summary is empty:

- `records` is 0 and `window` is `None`.
- The numbers are 0, and the dicts and the lists are empty.
- `longest_hold` and the `kube_proxy` fields that need metrics are `None`.
- `raw` is `{}` if the sampler wrote no file.

`LockSummary` (`xtables_lock`):

- `held_seconds`: the time that a process held the lock
- `held_by_comm`: the hold time by the comm of the holder
- `waiting_seconds`: the time that one or more processes waited for the lock
- `max_waiters`: the highest number of waiters
- `max_waiters_by_comm`: the highest number of waiters by comm
- `longest_hold`: the longest hold, a `LockHold`
- `LockHold` has `comm`, `cmd`, `seconds` and `at` (its start)

`CniExecSummary` (`cni_exec`):

- `method`: `proc_connector` or `poll` (the `/proc` scan)
- `processes`: the number of traced processes
- `by_program`: a `ProgramStats` for each program
- `ProgramStats` has the durations in seconds: `count`, `total`, `p50`, `p90` and `max`
- `by_cni_command`: a `ProgramStats` for each "program CNI_COMMAND", for example "portmap ADD"
- `by_parent`: the process count by "program<-parent", for example "iptables<-portmap"
- `max_concurrent`: the highest number of traced processes at the same time
- `max_concurrent_by_program`: the same number by program
- `longest`: the five longest processes, a list of `Process`
- `Process` has `program`, `args`, `parent`, `cni_command`, `start`, `end`, `duration` and `raw` (the record)
- `lost_events`: the number of receive overflows of the proc connector

`ProcsSummary` (`procs`):

- `max_count`: the highest process count by program
- `max_orphaned`: the highest count of processes whose parent is PID 1, by program
- `oldest`: the highest age of a process by program, in seconds
- `max_by_parent`: the highest process count by "program<-parent"
- `last`: the process count by program in the last record: the processes that stay at the end
- `peaks`: the highest count by program in each span of 5 s, a list of `Peak`
- `Peak` has `t` (the start of the span, in seconds after the first record) and `count`

`PressureSummary` (`pressure`):

- `max`: the highest value of each PSI `avg10` field (for example `cpu_some_avg10`) and of `load1`

`KubeProxySummary` (`kube_proxy`):

- `unreachable_samples`: the records with no metrics (no answer, or an answer that is not 200 OK)
- `first_reachable`: the time of the first record with metrics, in seconds since the boot
- `syncs`: the number of syncs of the proxy rules during the observation
- `sync_seconds`: the total time of these syncs
- `max_mean_sync_seconds`: the highest mean sync time between two records
- `restore_failures`: the number of failed `iptables-restore` calls during the observation
- `last`: the metrics of the last record with metrics
- The fields from `first_reachable` to `restore_failures` are `None` if no record has metrics.

#### Limits and results

- Each sampler file has a maximum size of 256 MiB for each boot. The agent drops the later records.
- The deadline is `max_duration` (default `"6h"`) after the start of the block, by the clock of the node.
- In each boot, the samplers stop at the deadline.
- The unit does not start the samplers after the deadline.
- `obs.segments[node.name]` has one segment for each boot of the node, in the order of the boots.
- A segment has `seq`, `boot_id`, `started`, `stopped` and `summaries`.
- `summaries` of a segment has one field for each sampler, for example `seg.summaries.xtables_lock`.
- A sampler with no data in that boot has an empty summary.
- `from_boot` of a segment is true if the boot unit started the samplers in that boot.
- `errors` of a segment has the error of each failed sampler and each full file.
- `path` of a segment is the directory of the raw records (JSON lines), relative to the run directory.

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

Use `stopping.wait(seconds)`, not `time.sleep`.

If the task raises an exception, the run records the error, and the test continues.
At the end, the status is `failed` (exit code 1).

To do something at a time in the next boot of a node, call `t.after_new_boot`
before the reboot:

```python
t.after_new_boot("release-flannel", node, lambda: t.k8s.patch("v1", "Node", node.name, on), delay=120)
node.reboot()
```

`t.after_new_boot` reads the current boot ID from the node over SSH.
Thus the node does not have to be in the API at the call.
The task waits until the API reports a new boot ID, then waits `delay`
seconds, then runs the function.
If the node has no new boot in 30 minutes, the task records an error, and the test fails.

### Network namespaces

A node has a host network namespace (`node.netns`), and a pod has one network
namespace (`t.pod_netns(pod)`). `t.pod_netns(pod).run(["ip", "route"])` runs an exact command in
the namespace of the pod, with the tools of its node.

```python
a, b = t.pod_netns(pod_a), t.pod_netns(pod_b)
t.check(a.probe(b).count(5).run().expect_reachable())
t.check(a.probe(b).run().expect_mtu(1450))
state = node.netns.tc("eth0")               # None if the device does not exist
if state is None:
    raise NotFound(f"{node.name}: no device eth0")
t.check(state.expect_filter("ingress", "flower", offloaded=True))
```

A question such as `tc()` returns `None` for "not there".
`scenarios/examples/tc_rules.py` puts this check in its helper `tc_state()`.

An `expect_*` method returns an `Expectation`: a name, a result, the node and
the evidence. It records nothing. `t.check(expectation)` records it.

`scenarios/examples/` has more examples.

### Shared code

Put shared code in a `lib/` directory next to the test or in a parent
directory. ktest adds the nearest `lib/` to the import path. For an example, see
`scenarios/flannel/lib/flannel`.

### Checklist

1. The docstring states the question in one sentence.
2. The test cleans up its own resources at its start and at its end. The names
   are fixed and come from the test name.
3. The test makes sure that the system is healthy before it makes a change.
4. Each wait has a timeout.
5. Each check name states the expected result.
6. The test collects the logs that you need after a failure.
7. The test does not depend on another test. It has `parallel=True` only if it
   changes no state that another test can see.
8. Two runs in a row pass (`--repeat 2`) on a temporary cluster.
9. `make test` passes (ty, ruff check, pylint and ruff format).

## Use the platform from Python

[ktest-api](https://github.com/asdf57/ktest-api) gives the same platform objects
as `t` in a program without a test file.
Its README tells how to use a `Platform`.
Its `demos/` directory has examples.

To use a ktest site file in such a program, read it with ktest.
Then give its values to `ktest_api.Platform`. The `cmd/` commands do this:

```python
import ktest_api
from ktest.engine.site import load, platform_keywords

site = load("site.yaml")             # raises SiteError if the file is not valid
with ktest_api.Platform(**platform_keywords(site)) as api:
    ...
```

## Commands

Each Python file in `cmd/` is a `ktest` command.
`cmd/drain_and_reboot.py` gives `ktest drain-and-reboot`.
`ktest --help` shows these commands in the section "Custom".
ktest uses [click](https://click.palletsprojects.com) for the arguments and options.

`@command` adds `--site`. It opens a ktest-api `Platform` from the site file and gives it to the function.
When the function ends, the platform closes.
It undoes nothing: the command cleans up its own changes.
An error gives the line `ktest: <error>` and exit code 2.

```python
# cmd/uptime.py: `ktest uptime [NODE...]`
import click
from ktest_api import NodeGroup, NotFound, Platform
from ktest.cli import command

@command
@click.argument("nodes", nargs=-1)
def uptime(api: Platform, nodes: tuple[str, ...]) -> None:
    """Show the time since the last boot of each node (default: all nodes)."""
    found = [api.node(n) for n in nodes]          # api.node() returns None for an unknown name
    ...
```

The function must have the name of the file. `ktest --help` lists all commands.
An installed package contains `cmd/`, so the commands work in any directory.

## Results

Each run writes a run directory:

```
runs/<UTC time>-<test>-<id>/     (runs/latest is the newest run)
  log.txt            the log, with Ansible output
  verdicts.json      the status, completed, each check, the errors
  metrics.json       the values from t.metric
  junit.xml          the verdicts for CI
  timeline.jsonl     each step, check and change, with a time
  collect/cluster/   the nodes, the pods and the events of the cluster (JSON)
  collect/<node>/    the output of t.collect
  series/            sampler records
  artifacts/         files from t.artifact
  run.json  params.json  site.yaml
```

`log.txt` has the log of the test and of ktest-api (the logger `ktest_api`).
ktest sets the logger `httpx` to WARNING. Thus the log does not show each HTTP request.

Exit codes:

| Code | Status | Meaning |
|---|---|---|
| 0 | `passed` | each check passed |
| 1 | `failed` | a check failed, or a background task raised an exception |
| 2 | `error` | the test did not start: the test file, the params or the site has an error |
| 3 | `stopped` | the test stopped before its end (an exception or a signal). Its cleanup may not have run |

`verdicts.json` has `completed`: true if the test function reached its end.

A sweep exits with the highest exit code of its runs.
A sweep stops after a run with exit code 3.

To run tests many times and compare the metrics:

```sh
uv run ktest run scenarios/a.py scenarios/b.py --repeat 5   # order: a b a b ...
uv run ktest run ... --resume runs/sweep-<id>               # continue the sweep; each run that did not pass or fail runs again
uv run ktest compare runs/sweep-<id>                        # median, min and max of each metric
```

## Development

```sh
make venv     # the virtual environment in .venv (then: source .venv/bin/activate)
make test     # all checks (see below)
make fmt      # formats the Python code with ruff format
make agent    # builds the node agent for amd64 and arm64 into .cache/
make wheel    # the release wheel in dist/, with the agents
```

`make test` runs these checks:

- ty, `ruff check`, pylint (only the checks that ruff and ty do not have) and `ruff format --check`
- gofmt, go vet and go test of the agent, if Go is installed
- the Python tests with coverage, also real `ktest run` commands against fake nodes

ktest gets ktest-api from its git branch `main`, over SSH. `uv.lock` pins a commit.

To use the newest `main`, run this command:

```sh
UV_NO_GITHUB_FAST_PATH=1 uv lock --upgrade-package ktest-api --refresh-package ktest-api
```

Without the variable, uv can get an old commit from GitHub.

To change ktest-api and ktest together, use a checkout of ktest-api:
`uv add --editable ../ktest-api`. Do not commit that change.

## License

MIT. See `LICENSE`.
