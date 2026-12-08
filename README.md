# ktest

ktest tests a running Kubernetes platform: networking, node reboots, startup
races, iptables contention, scale. You tell it three things (the nodes, how to
SSH to them, and a kubeconfig) and write tests as short Python files. A Go
engine does the actual work, records an undo for every change a test makes,
and puts everything back when the test ends, however it ends.

[DESIGN.md](DESIGN.md) has the full design. This README is the practical
guide: how to run tests and, mostly, how to write them.

## Quick start

```sh
git clone <this repo> && cd ktest
./ktest init --kubeconfig ~/.kube/config --ssh-user root --identity ~/.ssh/id_ed25519
./ktest doctor                   # can ktest reach the API and every node? (SSH, sudo, clock, tools)
./ktest run scenarios/smoke.py   # a first, harmless test
```

`./ktest init` writes `site.yaml`, the description of your site. With an
Ansible inventory, `--from-ansible-inventory "$ANSIBLE_INVENTORY" --group lab`
fills in the nodes for you (their names must match the Kubernetes node names).

`./ktest` builds itself from this checkout when Go is installed; otherwise it
downloads the pinned release and verifies its checksum. Running tests needs
only bash, ssh, curl and python3, so a fresh clone in a homelabc container
works as is.

### Try it on a throwaway cluster

```sh
make kind                        # a local kind cluster with SSH into its nodes
./ktest run scenarios/smoke.py --site .cache/kind/site.yaml
./ktest run scenarios/examples/restart_kubelet.py --site .cache/kind/site.yaml
make kind-down
```

`scenarios/examples/` shows what can be tested, each in a few lines:

| Example | What it checks |
|---|---|
| `restart_kubelet.py` | a node and its pods recover from a kubelet restart (the tutorial below) |
| `pod_connectivity.py` | pods on different nodes reach each other both ways: loss, latency, path, path MTU, node to pod |
| `vlan_connectivity.py` | VLAN subinterfaces: same VLAN connects (path, MTU), different tags stay isolated |
| `tc_rules.py` | a tc rule is accepted, programmed in software or hardware, and actually matches traffic |
| `observe_pods.py` | node samplers (xtables lock, CNI execs, pressure, kube-proxy) while pods come and go |

## Writing a test

### A test is one Python file

Here is a complete test, `scenarios/examples/restart_kubelet.py`. It restarts
kubelet on a node and checks that the node recovers:

```python
"""Does a node recover when kubelet restarts?

Restarts kubelet on the node given with --set node=<name>, then checks that the node turns Ready
again and that its pods settle, and records how long that took. The README's
"Writing a test" section walks through this file.
"""

import time

from ktest import Test, param, scenario


@scenario(
    requires=["node.exec"],
    params={
        "node": param(str, doc="the node to restart kubelet on"),
        "restarts": param(int, 1, doc="how many times to restart kubelet"),
    },
)
def restart_kubelet(t: Test, node: str, restarts: int) -> None:
    target = t.node(node)

    with t.step("node is healthy before we start", node=target):
        t.wait.pods_settled(target, timeout="5m", record="pods settled before the restart")

    for attempt in range(1, restarts + 1):
        with t.step(f"restart kubelet ({attempt} of {restarts})", node=target):
            started = time.monotonic()
            target.exec("systemctl restart kubelet")

            # Raises (ending the test) if the node does not come back in time.
            t.wait.node_ready(target, timeout="3m", record="node Ready after the restart")
            # Pods that don't settle fail the check below, but the remaining restarts still run.
            settled = t.wait.pods_settled(target, timeout="5m", on_timeout="return")
            t.check("pods settled after the restart", settled, node=target)

            t.metric("recovery_after_kubelet_restart", time.monotonic() - started, unit="s", node=target)

    # Saved into the run directory when the test ends, pass or fail.
    target.collect("kubelet.log", "journalctl -u kubelet -b --no-pager -n 300")
```

Piece by piece:

- **The docstring** says what question the test answers. `ktest describe`
  shows it, so write it for someone who has never seen the test.
- **`@scenario`** marks the function ktest runs.
  - `requires` lists what the test needs from the site (`node.exec`,
    `node.reboot`, `ansible.play`, `cluster.apply`). If the site can't provide
    one, the test is refused before it starts.
  - `params` are knobs you can set from the command line
    (`--set restarts=3`), each with a type, a description and, unless the
    test can't run without it (`node` here), a default.
- **`t`** is the test's handle on everything: the nodes, the cluster, waiting,
  checks, and the results.
- **Steps** (`with t.step(...)`) split the test into named phases. They show
  up in the log and the timeline, so a failure says which phase it was in.
- **Checks** (`t.check(name, ok)`) are the assertions. A test passes when no
  check failed.
- **Metrics** (`t.metric`) are numbers you want to compare across runs.

Most tests have this shape: **make sure the system is healthy, do the thing,
wait for the outcome, check it, record the numbers.** The Flannel trials below
follow it too.

### Run it

```sh
./ktest run scenarios/examples/restart_kubelet.py --set node=beelink --dry-run         # shows what it would change; changes nothing
./ktest run scenarios/examples/restart_kubelet.py --set node=beelink --set restarts=2
./ktest describe scenarios/examples/restart_kubelet.py              # its docstring, requirements and params
```

Use `--dry-run` with every new test first. Commands that only read run for
real, so you see what the test would see. Anything that would change something
is printed instead of done.

So in a dry run nothing you changed is really there. Code that reads back its
own changes, or judges the outcome of a reboot, should stop early:

```python
if t.dry_run:
    return
```

### Talking to nodes

```python
node = t.node("beelink")                # `for node in t.nodes:` loops over all; t.nodes[0] is the first
result = node.read("cat /proc/loadavg") # only reads; runs even in --dry-run
node.exec("systemctl restart kubelet")  # changes the node; skipped in --dry-run; raises if it fails
node.exec("touch /run/marker", undo="rm -f /run/marker")   # undone when the test ends
t.shell("./tools/flip-switch-port.sh 12", check=True)       # runs here, on the machine running ktest
```

`read`, `exec` and `t.shell` all return a result with `.ok`, `.rc`, `.stdout` and
`.stderr`, plus `.lines()` and `.json()` / `.json_list()` for tools that print JSON.
Common questions have their own calls:

```python
node.file("/run/flannel/subnet.env")          # the content, or None if missing (sysctls: /proc/sys/...)
node.has_file("/etc/cni/net.d/10-flannel.conflist")
node.interfaces()                             # typed: name, kind, vlan_id, mtu, up, addresses
node.pods()                                   # the pods the API has on this node
node.k8s_object()                             # the API's Node object
sandboxes = node.read("crictl pods -o json").json().objs("items")
sandboxes[0].str("metadata", "name")          # typed reads along a path; JSONError names a bad one
```

Whatever ktest hands back as JSON (Kubernetes objects, `.json()`, `hostvars`, sampler
summaries) is a `Json`: a dict with `.str/.int/.float/.bool(*path, default=...)`,
`.obj()`, `.objs()`, `.strs()`, `.list()` and `.has()`. Node commands run with sudo unless you pass `sudo=False`; `t.shell`
is skipped in `--dry-run` unless you pass `readonly=True`.

An undo is written to the journal *before* its change runs, so a crash in
between still gets cleaned up. That means an undo must also succeed when
there is nothing to undo: `! ip link show eth0.100 > /dev/null 2>&1 || ip link del eth0.100`,
not just `ip link del eth0.100`.

Keep the difference in mind: **`read` is for looking, `exec` is for
changing.** That is what keeps `--dry-run` honest.

To do the same thing on many nodes, give `run` a function that takes one
node. It runs on all of them at the same time and returns the results in
node order:

```python
uptimes = t.nodes.run(lambda n: n.read("cut -d. -f1 /proc/uptime").stdout)   # every node

coordinators = t.nodes.filter_by_group("k8s_coordinators")   # an Ansible inventory group
coordinators.run(lambda n: n.exec("systemctl restart kubelet"))
first = coordinators[0]                                        # it is a list: index it, loop over it
port = first.hostvars["api_port"]                              # as a play sees hostvars[host]
first.groupvars["k8s_coordinators"]                            # that group's own vars, by group name
first.groups                                                   # ["k8s", "k8s_coordinators"]
```

`run` waits for every node. If any of them raised, it raises the first
failure (in node order), and the error's notes list every node that failed.

Groups and vars come from the Ansible inventory named in the site file
(`ansible.inventory`), matched by node name, and are read once per run the
first time a test asks. `hostvars` has everything merged the way Ansible
merges it; `groupvars` keeps each group's own vars apart (`"all"` included).

### Talking to the cluster

```python
t.k8s.apply({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "demo", "namespace": "default"}})
configmap = t.k8s.get("v1", "ConfigMap", "demo", namespace="default")   # None if it does not exist
pods = t.k8s.pods(node=node)
t.k8s.patch("v1", "Node", node.name, {"metadata": {"labels": {"demo": "yes"}}},
            undo={"metadata": {"labels": {"demo": None}}})   # or undo=False: keep it
t.k8s.delete("v1", "Pod", "web-0", namespace="default")
```

Objects you `apply` are deleted again when the test ends. Pass `undo=False` to
keep them.

### Waiting

Tests mostly wait for something to happen. Use `t.wait`, not `time.sleep`:

```python
t.wait.node_ready(node, timeout="3m")
t.wait.pods_settled(node)                 # every pod on the node Running and ready (or finished), none terminating
t.wait.until(lambda: node.ok("test -s /run/flannel/subnet.env"), timeout="10m", what="Flannel ready")
```

When time runs out, a wait raises (`WaitTimeout`, or `TimeoutError` from
`until`), which ends the test as an error unless you catch it. `node_ready`
and `pods_settled` take two options that change that:

- `on_timeout="return"` hands back a falsy result instead, so the test can
  decide what a timeout means.
- `check="name"` records the outcome as a check, pass or fail.

Inside background functions, use the waits that stop with the test:
`t.wait.new_boot(node, old_boot_id, interval, stopping)` and
`t.wait.file(node, path, interval, stopping)` return False when the test is
ending before the thing happened.

### Checking and measuring

```python
t.check("sudo works", whoami.ok, node=node, evidence=whoami)
t.check("kube-proxy synced", syncs > 0, severity="warn")   # reported, but never fails the test
t.metric("all_pods_running_after_reboot", seconds, unit="s", node=node)
```

Give every check a name that reads as the expected behaviour ("node Ready
after the restart"). When it fails, that name is what you see. `evidence` is
shown next to a failed check: pass the command result or the object that
proves it.

### Saving evidence

```python
node.collect("kubelet.log", "journalctl -u kubelet -b --no-pager")   # runs when the test ends, pass or fail
t.artifact("summary.json", {"pods": len(pods)})                      # write a file into the run directory now
t.note("deletions.log", "web-0 gone after 12 s")                    # one timestamped line in a side log
```

Collectors run at the end even when the test failed half-way, which is when
you need them most.

### Rebooting a node

```python
boot = node.reboot()          # returns only once the node is back with a new boot ID
t.wait.node_ready(node, boot_id=boot.new_boot_id)
```

A reboot counts only if the node's boot ID changed; ktest never assumes it
happened. ktest asks on the terminal first unless you pass `--yes`, and reboots
at most `guards.max_disrupted` nodes at a time (1 unless the site file says
otherwise).

How the reboot is done is up to the site. The default is SSH; `site.yaml` can
use an Ansible play or your own script instead
(`backends: {node.reboot: {exec: {command: ./my-reboot.sh}}}`). Tests don't
change either way.

### Site actions: what only your site knows how to do

Some things depend entirely on the site: a cold boot goes through the BMC, a
reprovision through your PXE or cloud API, a "reboot the OS only" through
kexec. Write each one once, as a Python function in a file the site file lists
under `actions:`, and call it in any test through the node:

```python
# site/actions.py                    (site.yaml: actions: [site/actions.py])
from ktest import Node, Test, action


@action(reboots=True)
def cold_boot(t: Test, node: Node) -> None:
    bmc = node.hostvars["bmc_address"]          # from the Ansible inventory
    t.shell(f"ipmitool -I lanplus -H {bmc} -U admin -E chassis power cycle", check=True)


@action(reboots=True, timeout="45m")
def reprovision(t: Test, node: Node, image: str = "stable") -> None:
    t.ansible.play("plays/reprovision.yml", limit=node, vars={"image": image})


@action
def firmware_version(t: Test, node: Node) -> str:
    return node.read("cat /sys/class/dmi/id/bios_version", check=True).stdout.strip()
```

```python
# in a test
boot = node.reboot(via="cold_boot")          # back with a new boot ID, like node.reboot()
t.wait.node_ready(node, boot_id=boot.new_boot_id)
node.reboot(via="reprovision", image="canary")
t.log(node.action("firmware_version"))
t.nodes.filter_by_group("k8s_workers").run(lambda n: n.action("firmware_version"))
```

- An action is `fn(t, node, ...)`: anything after `node` comes from the call,
  `node.action(name, ...)`, or the keywords of `node.reboot(via=name, ...)`. It can do whatever a test can: `t.shell` to run a command here,
  on the machine running ktest, `node.exec`, `t.ansible.play`, `t.k8s`.
- With `reboots=True` the action only has to *start* the reboot. ktest does
  the rest exactly as for `node.reboot()`: the guards and the confirmation
  before, the boot ID noted, observations carried into the next boot, and the
  wait (up to `timeout`, default 15m) for the node to answer with a new boot
  ID. `node.reboot(via=...)` returns that `Boot`; calling a rebooting action
  with `node.action()` (or a plain one with `reboot(via=)`) is an error. If the action raises, the reboot is
  called off and the error is raised in the test.
- Calling an action the site doesn't have fails with the list of the ones it
  does. A test that needs one can say so in its docstring; health recipes can
  use actions too (a fix that cold-boots a hung node).

### Running Ansible plays

```python
t.ansible.play("plays/thing.yml", limit=node,
               vars={"mode": "install"}, undo_vars={"mode": "uninstall"})
```

Plays are resolved against the site's `ansible.project_dir`. With `undo_vars`
(or `undo_play`), the play runs again with those variables when the test ends.

### Watching a node closely

For timing questions (who held the iptables lock, when the CNI plugins ran),
start the node samplers around what you want to watch:

```python
with t.observe(node, "xtables_lock", "cni_exec", "pressure", "kube_proxy") as obs:
    node.reboot()             # the samplers keep going in the new boot, from before containerd starts
    t.wait.pods_settled(node)
lock = obs.summary("xtables_lock", node)    # held_seconds, max_waiters, longest_hold, ...
```

### Doing two things at once

Some tests need something to keep happening while the main action runs: churn
Deployments, delete pods, hold a label off a node. Hand `t.background` a name
and a function of one argument, `stopping`, an event set when it should stop
(pass other arguments with a lambda, so they are type-checked):

```python
from ktest.workloads import churn

background = t.background("churn", lambda stopping: churn(t, "default", "app=web", 5, stopping))   # a restart every 5 s
...
background.stop()             # or let the test's end stop it
```

Your own functions take `stopping` too:
`def my_action(t: Test, ..., stopping: threading.Event) -> None`, returning
soon after `stopping` is set (wait with `stopping.wait(seconds)`, not
`time.sleep`). If one raises, the error is recorded and the test errors.

### When things go wrong

Every change made through ktest is journalled before it happens. When the test
ends (passed, failed, crashed or interrupted with Ctrl-C), the journal is
undone in reverse order. If ktest itself dies, `./ktest recover runs/<id>`
finishes the job.

Undo only knows about what *this test* changed. Sometimes a failure leaves the
system broken in a way only the test understands. For that, give the test a
recovery hook:

```python
def put_node_back(t: Test) -> None:
    t.nodes.get("beelink").exec("systemctl start kubelet")

@scenario(requires=["node.exec"], recover=put_node_back)
def my_test(t: Test) -> None: ...
```

It runs only when the test failed or errored. It runs after the evidence is
collected (so the broken state is captured first), then the site's health
recipes run, then undo. Problems that aren't
specific to one test belong in the site's health recipes instead (see
[Health and recovery](#health-and-recovery)).

### Sharing code between tests

Put shared code in a `lib/` directory next to (or above) the tests; ktest adds
the nearest one to the import path. Before writing a helper, check `ktest.*`:
it already has generic building blocks used across tests:

| Module | What it does |
|---|---|
| `ktest.reboots` | `reboot_and_watch`: settle, reboot, watch the recovery with pod states and an abort rule; returns a `MeasuredReboot` with `expect_recovered()` and `expect_not_aborted()` |
| `ktest.toggles` | `PlayToggle`: an experiment play switched on or off |
| `ktest.workloads` | `churn`: rolling restarts every N seconds |
| `ktest.pods` | `delete_and_time`: delete pods and time how long each takes to go |
| `ktest.timing` | `after_new_boot`: wait for a new boot, then a delay |
| `ktest.kube_proxy` | `programmed`: does kube-proxy have a chain for every Service? |
| `ktest.health` | health recipes (see below) |
| `node` / `pod` as network endpoints | `pod.read(cmd)` runs in the pod's netns with the node's tools; `interfaces()`, `address_of(ifname)`, `probe(other)` (`.via()`, `.size()`, `.count()`, `.run()` returning `expect_reachable/unreachable/path/mtu/loss/latency`), `tc(dev)` (`expect_qdisc`, `expect_filter(..., offloaded=)`, `packets()`) |

New capabilities follow the same shape: a method on the object it concerns
(`Node`, `Pod`, `Test`) that returns a result, and the result's `expect_*`
methods record the checks. See DESIGN.md §17.1.
| `node.at_boot(BootCommand(at, cmd))` | run a command N seconds into the next boot |
| `t.settings(section, defaults)` | read site-specific settings from `site.yaml`'s `vars:` |

### Checklist for a new test

1. The docstring states the question in one sentence, then what the test does.
2. The test makes sure the system is healthy before acting.
3. Changes use `exec`, `apply` or `play`, with an undo wherever the change should not outlive the test.
4. Waits have timeouts. Each timeout is either a check or deliberately handled.
5. Check names say what should be true.
6. Logs and state you'd want after a failure are `collect`ed.
7. `--dry-run` runs cleanly. `make typecheck` passes: tests are typed and checked with `ty`.

## Using ktest from your own Python

Everything `t` can do works outside a scenario too, with the engine in your process:

```python
from ktest import KtestClient

with KtestClient({
    "inventory": "/homelab/inventory/inventory.yaml",   # the nodes, their groups and vars
    "ssh_key": "~/.ssh/id_ansible_mgmt",                  # or {"beelink": "...", "zima": "..."}: a key per node
    # "kubeconfig": "...",                              # default: $KUBECONFIG, then ~/.kube/config
}) as api:
    node = api.node("beelink")
    print([i.name for i in node.interfaces()])
    node.exec("sysctl -w net.ipv4.tcp_keepalive_time=600", undo="sysctl -w net.ipv4.tcp_keepalive_time=7200")
# leaving the block undoes the changes (newest first) and writes the verdicts
```

The config is typed (`KtestConfig`); its keys are documented in `ktest/session.py`.
Host keys are checked strictly; `ansible_ssh_common_args` options such as
`HostKeyAlias` and `ansible_ssh_private_key_file` are taken from the inventory.
Each session is a run dir like any other (`./ktest-runs`; `ktest recover <dir>` if
Python dies before closing). `demos/` has short tours of a lab node (interfaces,
routes, iptables, crictl next to the API) and a few bigger examples.

## Reading a run

Each run gets a directory:

```
runs/<UTC time>-<test>-<id>/     (runs/latest points at the newest)
  log.txt             everything printed, including Ansible output
  verdicts.json       every check, the overall status, health findings
  metrics.json        the numbers from t.metric
  timeline.jsonl      every step, check, change and undo, timestamped
  collect/            cluster state (nodes, pods, events) and the node collectors
  artifacts/          files the test wrote (artifact, note)
  undo.jsonl          the undo journal
  run.json params.json site.yaml    what ran, with which settings, against which site
```

Exit codes: **0** passed, **1** a check failed, **2** error (the test raised,
was interrupted, or got bad input), **3** cleanup incomplete (run
`./ktest recover runs/<id>`).

To run tests many times and compare:

```sh
./ktest sweep scenarios/a.py scenarios/b.py --repeat 5      # interleaved: a b a b ...
./ktest sweep ... --resume runs/sweep-<id>                  # continue; errored runs are retried
./ktest compare runs/sweep-<id>                              # median/min/max of every metric per test
```

## Health and recovery

Undo reverts what a test changed. Health recipes deal with the system being
unusable for some other reason: a node that didn't come back, a stuck platform
claim, a label something else removed.

A recipe is a check that only looks, plus an optional fix. List recipe files in
`site.yaml` under `health:`:

```python
from ktest import Test
from ktest.health import recipe


def uncordon(t: Test, problem: str) -> None:
    for node in t.nodes:
        t.k8s.patch("v1", "Node", node.name, {"spec": {"unschedulable": False}}, undo=False)


@recipe("no node left cordoned", fix=uncordon)
def nothing_cordoned(t: Test) -> str | None:
    cordoned = []
    for node in t.nodes:
        spec = (t.k8s.get("v1", "Node", node.name) or {}).get("spec", {})
        if spec.get("unschedulable"):
            cordoned.append(node.name)
    if cordoned:
        return "cordoned: " + ", ".join(cordoned)
    return None
```

The check returns a description of the problem, or `None` when all is well.

- **When they run:**
  - before every test; a test doesn't run on a system with an unfixed problem.
  - after a failed test.
  - on demand with `./ktest health` (or `--dry-run` to only look).
- **One try per fix:** a fix runs once, then the check runs again. It counts
  as fixed only if the check is now clean.
- **Where findings go:** into `verdicts.json`. A sweep stops while a problem
  is unfixed.

## The Flannel lab trials

`scenarios/flannel/` reproduces the Flannel startup trials the lab ran on
2026-11-12/13 with the final v14 startup script. One scenario, `trial.py`,
runs one case: it does exactly what the lab's `trial.sh` + `ab-scale.sh` did
for that combination of conditions.

```sh
./ktest run scenarios/flannel/trial.py --set case=kill_hold_script --site <lab site>
./ktest run scenarios/flannel/trial.py --set case=kill_hold_script --set script=v13 ...
```

The cases are one table, `lib/flannel/cases.py`: a name, the question, the
lab's label, and the conditions:

```python
"kill_hold_script": Case(
    "Does the node recover when the hold script is SIGKILLed mid-boot?",
    "envapi-late240-chaoskill9-c5-hp8",
    replace(HELD, chaos=Chaos.KILL_HOLD_SCRIPT)),
```

- **Conditions** are named options, each documented in
  `lib/flannel/conditions.py` with the lab label part it stands for
  (`envapi`, `late240`, ...). `Chaos` is the disruption in the new boot, the
  command byte for byte as the lab ran it.
- **`Trial`** (`lib/flannel/reboot.py`) runs the lab's three phases:
  - `set_up` applies the conditions and starts the background disruptions;
  - `reboot` waits for a settled node, reboots it through the site's backend
    and watches it recover;
  - `measure` times the boot and reads the end state.

  A trial passes when every pod on the node is Running again, Flannel did not
  stall, and the startup script left nothing behind.
- **The label** is the lab's name for the combination: side logs start with
  it, and it's how `compare_lab.py` finds the lab's runs.
- **Words like "hold script" or "gated portmap"** are defined at the top of
  `lib/flannel/__init__.py`. Lab paths (node, script directory, plays, API
  address) come from the site file's `vars.flannel`.

Each trial inherits the node state the trial before it left behind. To
reproduce the lab's results, run them in the lab's order with the lab's
between-batch steps (`lab_steps/`), then compare:

```sh
scenarios/flannel/run_lab_sequence.sh --site <lab site>    # --from N to resume
python3 scenarios/flannel/tools/compare_lab.py <lab-data> <run dir>...
```

`lab_sequence.txt` lists the order. The runner stops where `ktest sweep`
would: on incomplete cleanup or an unhealthy system. `compare_lab.py` parses
both sides the same way and checks each number against the lab's final-v14
runs, using the lab's own run-to-run variation as the tolerance.

## Development

```sh
make test     # ty type checks, go vet, go test (incl. a fake-SSH reboot), Python unit tests
make dist     # static linux/amd64 + arm64 binaries and their release.sha256 lines
```
