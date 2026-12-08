# ktest: a modular Kubernetes platform tester

Status: skeleton implemented (roadmap step 1); see README.md for usage. Later
sections describe the target design; "Skeleton status" notes say what exists.

## 1. What it is

ktest tests a running Kubernetes cluster as a *platform*, not as an API:
the dataplane between every pair of nodes, what happens to a node across a
reboot, where pod startup time goes under load, and whether the node-level
state (iptables, nftables, tc, VXLAN FDB, BPF programs) matches what the
cluster thinks it programmed.

It takes three inputs and nothing else is mandatory:

1. what the nodes are,
2. how to SSH to them,
3. a kubeconfig.

The usage target is: clone the repo into any shell that has those three
things (for example a `homelabc` container) and run a test.

```sh
git clone <ktest> && cd ktest
./ktest init --kubeconfig ~/.kube/config --ssh-user keiichi   # writes site.yaml
./ktest run scenarios/mesh.py
./ktest run scenarios/reboot_recovery.py --sweep hostport_pods=0,40,80 --repeat 3
./ktest report runs/latest
```

### Goals

- Generic: any CNI, any kube-proxy mode, any way of rebooting a node.
- Modular: tests ask for *capabilities*; a site profile maps capabilities to
  *backends* (SSH, Ansible, IPMI, ...). New backends and probes plug in without
  touching tests.
- Easy tests: written in Python against a small SDK; all heavy work
  (watches, sampling, safety, undo, results) lives in the Go engine.
- Safe: every mutation has a registered undo that runs on any exit path and
  can be resumed after the runner dies.
- Measurable: every run leaves a self-contained directory of raw data, a
  timeline, verdicts and a report; trials can be swept and compared.

### Non-goals

- Building or upgrading clusters (that is Ansible's job; it can be *called*).
- Replacing Kubernetes conformance (sonobuoy/e2e can be called as a step).
- A long-running service or API. ktest is a CLI; a run starts and ends.

## 2. Lessons from the Flannel investigation

The Flannel startup work in `homelab/flannel-investigation` is the
reference workload. Its harness grew by accretion, and ktest should make each
of these patterns first-class instead of bash:

| Ad hoc harness                                    | ktest concept |
|---------------------------------------------------|---------------|
| `trial.sh` label grammar (`h64-hp80-chaoskill9-`) | typed scenario **params** + **sweeps** |
| `experiments/*` with `mode=install/uninstall`     | **ansible callable with undo pair** |
| `ab-scale.sh` boot_id loop around the reboot      | `node.reboot` capability, always boot-ID verified |
| "wait until settled and kube-proxy programmed"    | reusable **wait conditions / preconditions** |
| `collect-run.sh` on every exit (trap)             | **collectors** run on every exit path |
| `measure-boot.sh` parsing journals                | **boot timeline** observer |
| `lock_sampler`, `exec_trace`                      | agent **samplers** (xtables lock, exec trace) |
| `boot_chaos` command at uptime N                  | **chaos** callables scheduled relative to boot |
| `TRIALS-auto.log`, `summarize-run.sh`             | per-run `verdicts.json`, `ktest compare` |
| "ALL PODS RUNNING" printed when it merely timed out | verdicts come from verified state, never from loop exit |
| leaked CNI-DN chains, IPAM reservations           | built-in **leak checks** |

Mechanisms ktest has to be able to observe directly (all seen in that work):
xtables lock holder and queue depth; kube-proxy full-sync durations; CNI
ADD/DEL counts and durations relative to "CNI ready"; Flannel crash on the
kubernetes ClusterIP before kube-proxy programmed it; portmap swarms; stuck
Terminating pods from failed DELs; Multus init "Text file busy".

## 3. Architecture

One Go binary, `ktest`, plays three roles:

```
                ┌────────────────────────── runner host (laptop, homelabc container, CI) ─┐
                │                                                                          │
 scenario.py ──►│  python SDK ──JSON-RPC over unix socket──►  ktest engine                 │
                │                                             ├─ site + capability router │
                │                                             ├─ backends (ssh, ansible,  │
                │                                             │   k8s, local, exec plugin)│
                │                                             ├─ undo journal + guards     │
                │                                             ├─ k8s watchers / load gen   │
                │                                             ├─ observer hub (timeline)   │
                │                                             └─ results writer            │
                └───────────────────────┬──────────────────────────┬──────────────────────┘
                                        │ kube API                 │ SSH
                         ┌──────────────▼──────────┐   ┌───────────▼───────────────┐
                         │ ktest agent DaemonSet   │   │ ktest agent as transient  │
                         │ (steady state)          │   │ systemd unit (boot window,│
                         │ ktest mesh pods         │   │ broken CNI)               │
                         └─────────────────────────┘   └───────────────────────────┘
```

- `ktest run|sweep|report|compare|recover|serve|init|doctor`: the CLI and engine.
- `ktest agent`: the node agent (probes, samplers, collectors).
- `ktest mesh`: the traffic endpoint used by dataplane tests (TCP/UDP/HTTP
  echo, ICMP, sized DF probes, iperf-like throughput).

Same binary everywhere means one version, one supply chain, and the SSH
delivery path needs no registry.

### 3.1 Why Go engine + Python tests

- The engine does the work that must be fast, concurrent and correct
  (informers on thousands of pods, many SSH sessions, sampling at 100 ms,
  undo on SIGINT). Go and client-go are the natural fit; kube-burner and
  clusterloader2 made the same choice.
- Tests are logic-heavy and change often; Python reads well and the people
  writing tests already write Ansible and Python operators.
- Safety is in the engine, not the test: if a test script crashes, hangs or
  is killed, the engine still runs undo and collectors. The SDK is a thin RPC
  client, so a test cannot skip the safety layer by accident.
- The protocol is the product: JSON-RPC 2.0 over a unix socket, with a JSON
  Schema generated from Go types. Python is the first client; a Go or bash
  client is possible later without engine changes.

### 3.2 Process model of a run

1. `ktest run scenarios/x.py` loads `site.yaml`, opens `runs/<id>/`, checks
   the site (`doctor`-lite: API reachable, SSH to selected nodes, clocks).
2. Before anything else the engine runs `python3 -m ktest.runner describe
   x.py` to get the declared params and requirements, converts `--set`
   values to the declared types and validates capabilities against the site.
3. Engine creates a unix socket and starts `python3 -m ktest.runner run x.py`
   with `KTEST_SOCKET`, `KTEST_RUN_DIR` and the SDK on `PYTHONPATH`. The SDK
   is standard-library only, so any `python3` works (no uv, no venv).
4. The test body runs; each SDK call is one RPC. Long operations return
   handles; observers stream into the engine, not into Python.
5. On return, exception, SIGINT, timeout or lost socket: engine stops
   observers, runs collectors, runs the undo journal in reverse, writes
   verdicts, renders the report. Exit code = verdict.

## 4. Inputs: the site file

Minimal (everything else is discovered or defaulted):

```yaml
# site.yaml
kubeconfig: ~/.kube/config
ssh:
  user: keiichi
  identity: ~/.ssh/id_ed25519
  # certificate: ~/.ssh/id_ed25519-cert.pub
  # proxy_jump: bastion
  # known_hosts: ~/.ssh/known_hosts   (strict by default)
  become: sudo
discover: true           # nodes from the kube API: name + InternalIP (default)
nodes:                   # optional overrides by name
  - name: beelink
    address: 10.1.1.28
```

Full form:

```yaml
kubeconfig: ~/.kube/lab.yaml
ssh: { user: keiichi, identity: ~/.ssh/id_ed25519, become: sudo }
discover: true                  # false = only the nodes listed here
nodes:
  - name: beelink
    address: 10.1.1.28          # SSH address; default = InternalIP
    user: root                  # overrides ssh.user
# `ktest init --from-ansible-inventory FILE [--group G]` writes these entries from an inventory.
guards:
  max_disrupted: 1              # nodes disrupted at the same time
  require_confirm: [node.reboot]   # unless --yes; site actions with reboots=True count as node.reboot
backends:                       # capability -> backend; omitted = default
  node.reboot: ssh              # default: ssh `systemctl reboot` + boot-ID check
  # node.reboot: { ansible: { play: plays/reboot.yml, vars: { reboot_reason: ktest } } }
ansible:
  inventory: /homelab/inventory/inventory.yaml   # also node groups/vars: node.groups, .hostvars, .groupvars
  project_dir: /homelab         # plays are resolved relative to this
results:
  dir: ./runs
health:                         # health recipe files (ktest.health), see §13.1
  - health.py
actions:                        # site action files (ktest.action): node.reboot(via="cold_boot"), node.action("bmc_address"), ...
  - actions.py
# planned: agent: {image, delivery}, results.prometheus_remote_write
```

Skeleton status: `ssh` uses the system OpenSSH client (so `~/.ssh/config`,
agents, certificates and jump hosts work), `strict_host_keys: false` switches
to accept-new for throwaway nodes, `become` is `sudo` or empty, and
`node.reboot` backends are `ssh` and `ansible`.

`ktest init` writes this from flags, the kube API and (optionally) an Ansible
inventory; `ktest doctor` verifies every node: SSH, sudo, boot ID, clock skew,
tools present (iptables/nft/tc/bpftool/conntrack), agent delivery.

## 5. Core concepts

| Concept        | Meaning |
|----------------|---------|
| **Scenario**   | A Python function decorated with `@scenario`; declares params, requirements, preconditions. |
| **Capability** | An abstract ability: `node.exec`, `node.copy`, `node.reboot`, `node.drain`, `node.chaos`, `cluster.apply`, `cluster.exec_pod`, `ansible.play`. |
| **Backend**    | Implements capabilities: `ssh`, `ansible`, `k8s`, `local`, `exec:` plugin. |
| **Site action** | What only the site knows how to do to a node (cold boot through the BMC, reprovision, kexec): a Python `fn(t, node, ...)` in the site's `actions:` files, called as `node.action(name, ...)`, or `node.reboot(via=name)` for one that reboots. With `reboots=True` it gets the `node.reboot` contract: guards, boot ID before, observations carried over, fails unless the boot ID changed. |
| **Callable**   | Anything a test invokes: capability calls, an Ansible play, a load job, a chaos action, an exec plugin. Mutating callables register an undo. |
| **Observer**   | Background data source for a time window: agent samplers, k8s watches, metric scrapes, journal tails. Writes timeline events and series. |
| **Probe**      | A point-in-time read: "dump tc on node X", "FDB of flannel.1", "iptables-save line count". |
| **Check**      | A named assertion over probes/observations with a verdict (`pass`/`fail`/`warn`/`error`) and evidence. |
| **Collector**  | Gathers raw artifacts at the end of a run (journals, `iptables-save`, events, pod list) on every exit path. |
| **Pack**       | A bundle of probes/checks/observers for one CNI or proxy mode, auto-enabled by detection. |
| **Run / Trial**| A run is one `ktest run`; a sweep is many trials (param combos x repeats), each its own run dir. |

## 6. Writing tests (Python SDK)

The SDK is synchronous (one call, one result) because tests read top to
bottom; concurrency happens in the engine. Background work uses context
managers.

### 6.1 Dataplane mesh

```python
from ktest import scenario

@scenario(requires=["cluster.apply"])
def mesh(t):
    m = t.mesh.deploy(networks=["pod", "host"])          # DaemonSet of `ktest mesh`, undo = delete
    res = m.matrix(
        kinds=["icmp", "tcp", "udp", "http", "dns"],
        pairs="all",                                     # every node to every node, incl. same node
        mtu_probe=True,                                  # DF pings up to the expected pod MTU
    )
    t.check("pod-to-pod reachable on every node pair", res.all_ok("pod->pod"))
    t.check("p99 cross-node RTT < 2ms", res.rtt("pod->pod", cross_node=True).p99 < 0.002)
    t.check("no fragmentation below the pod MTU", res.mtu_ok())
    t.packs.run_checks("dataplane")                      # e.g. flannel FDB/route completeness
```

### 6.2 Reboot recovery (the Flannel trial, generalized)

```python
from ktest import scenario, param

@scenario(
    requires=["node.reboot", "node.exec"],
    params={
        "hostport_pods": param([0, 40, 80], default=0),
        "contention_loops": param([0, 64], default=0),
    },
)
def reboot_recovery(t, hostport_pods, contention_loops):
    node = t.node(params.node)
    t.wait.pods_settled(node)                 # preconditions are plain waits at the start
    t.load.pods(node=node, count=80, hostports_per_pod=4, with_hostports=hostport_pods)

    if contention_loops:
        t.ansible.play(
            "ansible-roles/experiments/lock_contention/play.yml", limit=node,
            vars={"mode": "install", "lock_contention_loops": contention_loops},
            undo_vars={"mode": "uninstall"},
        )

    t.wait.settled(node)
    with t.observe(node, "xtables_lock", "kube_proxy_sync", "cni_exec", "boot_timeline"):
        boot = t.node(node).reboot()          # fails unless boot_id changed
        t.wait.node_ready(node, timeout="10m")
        t.wait.pods_running(node=node, timeout="20m")

    tl = boot.timeline
    t.check("CNI ready < 60s after kubelet", tl.since("kubelet_start", "cni_ready") < 60)
    t.check("all pods running < 5m after boot", tl.since("boot", "pods_running") < 300)
    t.check("no CNI iptables before CNI ready", t.obs("cni_exec").count(before="cni_ready", comm="iptables") == 0, severity="warn")
    t.checks.no_leaks(node)                   # CNI-DN chains, IPAM reservations, stuck Terminating
```

Sweep: `./ktest sweep scenarios/reboot_recovery.py --all --repeat 3 --order interleave`.

### 6.3 Scale / scheduling bottlenecks

```python
@scenario(params={"pods_per_node": param([50, 110, 250]), "qps": param([20, 50])})
def density(t, pods_per_node, qps):
    with t.observe("pod_lifecycle", "scheduler_metrics", "apiserver_metrics",
                   nodes="all", agent=["cni_exec", "xtables_lock", "cpu_pressure"]):
        job = t.load.run("templates/pause-pods.yaml", per_node=pods_per_node, qps=qps, burst=qps)
        job.wait_ready(timeout="15m")
        job.delete(wait=True)                 # teardown latency is measured too
    b = t.obs("pod_lifecycle").breakdown()    # per stage, per node, p50/p90/p99
    t.report.table("startup breakdown", b)
    t.check("p99 pod startup < 30s", b.total.p99 < 30)
    t.report.bottleneck(b)                    # names the dominant stage and node
```

### 6.4 iptables contention study

```python
@scenario(requires=["node.exec"], params={"services": param([1000, 10000, 25000])})
def iptables_contention(t, services):
    node = t.node(params.node)
    t.load.services(count=services, endpoints_on=t.nodes.others(node))  # endpoints elsewhere, like the p23b lab fix
    t.wait.kube_proxy_programmed(node)
    with t.observe(node, "xtables_lock", "kube_proxy_sync", "cni_exec"):
        t.load.pods(node=node, count=40, hostports_per_pod=4).churn(every="5s", duration="5m")
    lock = t.obs("xtables_lock")
    t.report.series("lock waiters", lock.waiters)
    t.report.table("lock hold time by holder", lock.hold_by("comm"))
    t.check("max xtables lock wait < 5s", lock.max_wait < 5)
```

### 6.5 Generic building blocks (one way of doing each thing)

Tests compose these instead of growing their own mechanisms:

| Need | Building block |
|---|---|
| An experiment switched on/off by a play with a mode var | `ktest.PlayToggle(play, localhost=...)`, `.set(t, node, on, vars)` (runs every time: the node ends in a known state), `.run(t, node, mode)` |
| A timed disruption in the next boot | `node.at_boot(BootCommand(at, command), tag=...)`: once, at N s since boot, arm file removed and synced first, logged with the tag, undone at cleanup |
| Something during a reboot, from the runner | `t.background(fn, *args)` calls `fn(*args, stopping=event)`; `ktest.timing.after_new_boot(t, node, old_boot, delay, action, stopping)`; `t.wait.new_boot(...)`, `t.wait.file(node, path)` |
| Endpoint churn | `ktest.workloads.churn(t, namespace, selector, every, stopping)`, `t.k8s.rollout_restart(kind, name, ns)` |
| Delete pods and time how long they take to go | `ktest.pods.delete_and_time(t, pods, log)` (by UID; metric `pod_gone_after_delete`) |
| A measured reboot | `ktest.reboots.reboot_and_watch(t, node, ready, settle_max, within, settle_ready, before_reboot, abort)` -> `MeasuredReboot` with `expect_recovered()`, `expect_not_aborted()`; parts: `node_settled`, `settle`, `watch_recovery`, `pod_states` |
| kube-proxy has programmed every Service | `ktest.kube_proxy.programmed(t, node)` |
| A shell script on the node | `node.run_script(path, *args)` |
| Side logs | `t.note(log, line)` (saved as artifacts at the end) |
| Site-specific settings | `t.settings(section, defaults)` over the site's `vars:` |

The Flannel trials are built from exactly these; what stays in
`scenarios/flannel/lib/flannel/` is only Flannel- and lab-specific: the
condition names, the chaos list, the lab's plays and load, the end-state line.

### 6.6 What the SDK exposes

```
t.nodes          [i], all(), others(), run(fn) on all at once, filter_by_group(g) (Ansible inventory)
t.node(n)        exec(cmd, undo=cmd) (skipped in --dry-run) / read(cmd) (read-only, always runs) /
                 boot_id() / reboot() / collect(name, cmd) / hostvars, groupvars, groups /
                 <site action>(...): cold_boot(), reprovision(), ... from the site's `actions:` files
t.shell(cmd)     a command on the runner (skipped in --dry-run unless readonly)
t.k8s            apply(manifest|template, vars) / delete / get / wait_for(condition)
t.ansible        play(path, limit, vars, undo_vars|undo_play)
t.mesh           deploy(), matrix(), throughput(), long_running(probe) -> loss over time
t.load           pods(), services(), run(template, ...), churn()
t.chaos          at(boot_time|now, action, node)  -- kill/stop/restart unit, cpu_hog, lock_hog,
                 netem, partition, clock_jump, delete_pod, ... (all with undo)
t.observe(...)   context manager over observers; t.obs(name) returns the data
t.probe(node, name)  point-in-time probe (tc, fdb, iptables_save, nft, bpf, conntrack)
t.check(name, cond, severity=fail, evidence=...)
t.checks         reusable check library (no_leaks, nodes_ready, no_crashloops, ...)
t.wait           settled(), node_ready(), pods_running(), kube_proxy_programmed(), condition(fn)
t.report         table(), series(), note(), bottleneck()
t.step(name)     context manager naming a phase in the timeline
```

Every mutating call returns a handle and registers its undo in the engine;
`handle.undo()` releases it early. Tests never write cleanup code.

## 7. Capabilities and backends

| Capability        | Default backend | Notes |
|-------------------|-----------------|-------|
| `node.exec`       | ssh             | `become` from site; mutating allowed |
| `node.copy`       | ssh (sftp)      | used for agent delivery |
| `node.reboot`     | ssh             | records `boot_id`, issues reboot, waits for SSH, **fails unless boot_id changed**; returns a boot handle with the timeline |
| `node.drain`      | k8s             | cordon + eviction; undo = uncordon |
| `node.chaos`      | agent           | actions scheduled at a node uptime via the agent's host-unit mode |
| `cluster.apply`   | k8s             | server-side apply, labelled `ktest.io/run=<id>`; undo = delete by label |
| `ansible.play`    | ansible         | `ansible-playbook` subprocess; progress streamed to the run log |

Backends are Go interfaces:

```go
type Backend interface {
    Name() string
    Capabilities() []Capability
    Check(ctx context.Context, node Node) error          // used by doctor/preflight
}
type Rebooter interface {
    Reboot(ctx context.Context, n Node) (BootResult, error)  // BootResult{OldBootID, NewBootID, ...}
}
```

**Exec plugins** add backends, probes or chaos actions in any language: an
executable in `plugins/` that reads one JSON request on stdin and writes JSON
lines (events, result) on stdout. Declared in the site:
`node.reboot: { exec: { command: plugins/pikvm-cycle.sh } }`. Power cycles,
reprovisioning and other site-specific operations are site actions (§5).

**Ansible as a callable.** `t.ansible.play(path, limit, vars, undo_vars=...)`
runs the play; when it succeeds, the engine journals the undo (`same play +
undo_vars` or `undo_play`). This matches the existing `mode=install|uninstall`
convention of `ansible-roles/experiments/*` so those roles work unchanged.
A catalog file can later give plays names and validated param schemas.

## 8. The node agent

`ktest-agent` is a separate small binary (~7 MB, standard library and
`x/sys` only) built from the same repo and version; the CLI is ~50 MB with
client-go and is never copied to nodes. The agent only runs **samplers**:
loops that must run on the node at sub-second intervals. Point-in-time state
(tc, routes, FDB, nft/iptables, files, units, journals) is read with plain
commands over SSH from the SDK (`node.read`, `node.journal`,
`node.boot_timeline`), not with agent code.

Delivery (SSH only; no image, no DaemonSet, no registry):

- The engine copies the agent for the node's architecture into
  `/run/ktest/<run>/` on a small private tmpfs it mounts at `/run/ktest`
  (memory only; `/run` itself is often `noexec`). Samplers run as transient
  systemd units (`systemd-run`, `RuntimeMaxSec` caps them so a dead runner
  never leaves them running). Undo stops them and unmounts the tmpfs once no
  run uses it.
- **Across an engine-driven reboot** an observation continues: the running
  segment is stopped and pulled, and a **one-boot sampler** is armed: a unit in
  `/etc/systemd/system` plus the agent in `/var/lib/ktest/<run>/`, ordered
  `Before=containerd.service kubelet.service`, gated on an arm file that its
  first start deletes (so it runs for exactly one boot even if the runner
  dies), read-only, capped by `RuntimeMaxSec`, removed by undo. After the boot
  the engine adopts it as the next segment, so data starts before containerd.
  This is the only thing ktest leaves on disk across a reboot (user decision
  2026-11-14).
- All commands to a node share one OpenSSH master connection (started with no
  stdio, `-N -f`), so bursts of reads and collectors do not hit sshd's
  `MaxStartups`; after a reboot ssh falls back to a direct connection.

### 8.1 Samplers

| Sampler        | How |
|----------------|-----|
| `xtables_lock` | Every 100 ms (configurable): holders and blocked waiters of `/run/xtables.lock` from the kernel's `/proc/locks` (device+inode match, waiters are the `->` lines), with comm and cmdline. Records on change and at least once a second; the summary treats them as a step function (held seconds by holder, waiting seconds, max waiters, longest hold). |
| `cni_exec`     | Every CNI plugin run (from the CNI bin dir) and every `iptables*`/`nft`/`ebtables` process: start, end, duration, argv, parent, `CNI_COMMAND`, container. Uses the kernel **proc connector** (netlink exec/exit events with kernel timestamps: every process, exact times). Where the kernel refuses it (non-initial namespaces, e.g. kind) it polls `/proc` every 50 ms and the result says `method: poll` (short processes can be missed, times are quantized). |
| `pressure`     | PSI cpu/memory/io `avg10`/totals and load every second. |
| `kube_proxy`   | kube-proxy's own metrics (`:10249`) every 5 s: syncs, sync seconds, full/partial, restore failures, pending changes; unreachable is recorded. |

All times are seconds since boot (`CLOCK_BOOTTIME`, the clock of `/proc`),
so samples line up with systemd and journal monotonic timestamps.

### 8.2 Mature tools first

ktest uses the node's own interfaces as the source of truth and does not
reimplement them: the kernel (`/proc/locks`, PSI, proc connector), systemd
(`systemctl show`, the journal), kube-proxy's metrics, iproute2/tc/bpftool/
nft/iptables/conntrack for the audits (section 17).

**Inspektor Gadget: not used** (decision 2026-11-14). Its `trace_exec` reports
execs only (no exit or duration, which is what lock-wait measurement needs),
it has no file-lock gadget, it needs kernel 5.10+ with BTF and a ~48 MB binary
plus gadget OCI images per node, and as a DaemonSet it starts after the
Flannel boot window ktest needs to see.

## 9. Test catalog (built-in scenarios)

### Dataplane
- **mesh**: pod->pod for every ordered node pair (and same node), host->pod,
  pod->host, over ICMP/TCP/UDP/HTTP; loss, RTT p50/p99.
- **services**: pod->ClusterIP from every node; NodePort on every node
  (incl. `externalTrafficPolicy: Local`); hostPort; LoadBalancer (MetalLB);
  session affinity; endpoints churn while probing (no dropped connections
  beyond a threshold).
- **dns**: CoreDNS from every node, NXDOMAIN storms, conntrack races (UDP).
- **mtu**: DF probes at sizes up to the pod MTU across nodes; detects
  VXLAN overhead misconfiguration and PMTU blackholes.
- **throughput**: iperf-like matrix pod->pod per pair, single and parallel
  streams; finds a bad NIC/cable/node.
- **masquerade/egress**: pod->external sees the node IP (ip-masq);
  pod->pod sees the pod IP (no SNAT inside the cluster).
- **overlay-path**: confirms cross-node pod traffic is actually encapsulated
  (underlay udp/8472 counters move, tunnel device counters move) and
  same-node traffic is not.
- **continuous-probe**: long-running mesh traffic during any other scenario
  (rollouts, reboots, CNI upgrades) -> downtime per pair in milliseconds.

### Node state
- **iptables/nft health**: rule counts, duplicate chains, leaked CNI-DN
  chains vs running hostPort sandboxes, KUBE-SVC chains vs Services with
  endpoints (the lab's "programmed" check).
- **xtables contention**: lock waiters and hold times under load; who holds it.
- **tc programmed**: generic expectations (pod with `kubernetes.io/
  egress-bandwidth` -> tbf/ingress qdisc on its host veth and measured
  throughput within 10%) plus pack expectations (cilium BPF on tc/tcx hooks
  of every lxc/host device).
- **IPAM consistency**: reservations == running sandboxes; nothing leaked.
- **sysctls/modules**: br_netfilter, ip_forward, rp_filter, nf_conntrack_max.

### Lifecycle and recovery
- **reboot-recovery**: per-node timeline (boot -> kubelet -> runtime ->
  CNI ready -> kube-proxy first sync -> node Ready -> all pods Running),
  stuck Terminating, CrashLoopBackOff during boot, leaks after.
- **rolling-reboot**: every node, one at a time (guards), with
  continuous-probe; SLO on per-node recovery and cluster-wide availability.
- **drain**: PDB respect, eviction time, uncordon.
- **component restarts**: kubelet, containerd, CNI pod, kube-proxy pod;
  dataplane continuity during each.
- **CNI rollout**: DaemonSet image change with continuous-probe running.

### Scale and scheduling
- **density**: N pods per node; startup breakdown and bottleneck.
- **burst**: create K pods at QPS Q cluster-wide; scheduler throughput.
- **services-scale**: many Services/endpoints; kube-proxy sync time and
  iptables size per node; programming latency (Service created -> reachable
  from every node).
- **churn**: create/delete loop for an hour; leaks and drift (soak).
- **api**: apiserver latency percentiles during load (from its metrics).

### Chaos (callables, combinable with any scenario)
kill/stop/restart a unit or process, delete a pod, cpu_hog, lock_hog
(`flock /run/xtables.lock`), netem (latency/loss on the underlay), partition
(drop underlay traffic between two nodes), clock_jump, disk_fill, reboot,
crash (sysrq), all schedulable "at uptime N" or "when condition".

## 10. Finding scheduling and startup bottlenecks

Each pod's lifecycle is split into stages from watch events, conditions,
kubelet events and the agent's CNI trace:

```
created ─► scheduled ─► kubelet seen ─► sandbox created ─► CNI ADD done ─► image ready ─► containers started ─► Ready
   │  scheduler queue     │  kubelet sync     │  CRI RunPodSandbox  │  CNI plugins     │  pull            │  probes
```

Sources: `PodScheduled`, `PodReadyToStartContainers`, `Initialized`,
`ContainersReady`, `Ready` condition times; Events (`Scheduled`, `Pulling`,
`Pulled`, `Created`, `Started`, `FailedCreatePodSandBox`, `FailedScheduling`);
scheduler metrics (attempt duration, pending pods by queue), kubelet metrics
(runtime ops, PLEG, pod start SLI); agent `cni_exec` (ADD duration per
sandbox) and `xtables_lock` (time waiting on the lock inside ADD).

The report shows, per node and cluster-wide, p50/p90/p99 per stage and names
the dominant stage ("p99 dominated by CNI ADD on beelink: 18 s of 21 s, of
which 15 s waiting on the xtables lock held by portmap"). Failures and
retries (`FailedCreatePodSandBox`, sandbox name reserved) are counted per stage.

## 11. Packs (auto-detected)

A pack is detected from the cluster (DaemonSets, ConfigMaps, kube-proxy
mode, node annotations) and contributes probes, checks and observers. Each
pack is a Go package plus optional Python check helpers.

| Pack                | Detect | Adds |
|---------------------|--------|------|
| `flannel`           | `kube-flannel` DS, `flannel.alpha.coreos.com/*` annotations | backend type; per node: `flannel.1` exists with expected MTU, FDB has every other node's VtepMAC -> public IP, neigh entries for each remote subnet, route per remote podCIDR via flannel.1 onlink, `subnet.env` matches node podCIDR; CNI-ready event = `subnet.env` written |
| `cilium`            | `cilium` DS | `cilium-dbg status` health, BPF programs on tc/tcx/XDP hooks, endpoint count vs pods, kube-proxy replacement checks, Hubble flows observer, NetworkPolicy tests |
| `kube-proxy-iptables` / `-nft` / `-ipvs` | kube-proxy ConfigMap mode | KUBE-SVC/IPVS service programming checks, sync metrics, xtables lock sampler only for iptables legacy |
| `multus`            | `kube-multus-ds` | thick vs thin, delegate exec tracing, `00-multus.conf` consistency, init install health |
| `metallb`           | `metallb-system` | LoadBalancer reachability from outside and from every node |
| `coredns`           | `kube-dns` Service | DNS checks |

`ktest packs` lists what was detected and why; `--pack`/`--no-pack` override.

## 12. Sweeps, trials and comparison

- `params` on the scenario are typed (int, str, bool, enum, duration).
- `ktest sweep x.py --set a=1,2 --set b=x,y --repeat 3 --order interleave`
  runs the product; `--combos file.yaml` runs a listed subset.
- `--order interleave` runs `a1 b1, a2 b1, ..., a1 b1 (repeat 2)` so drift
  over time does not bias one variant (the lab's overnight queue problem).
- Each trial is its own run dir with `params.json`; the sweep dir has
  `trials.jsonl`.
- `ktest compare runs/sweep-x --by hostport_pods --metric timeline.cni_ready`
  prints median/p90/min/max/stddev per group plus a significance hint.
- A sweep is resumable: `ktest sweep --resume runs/sweep-x` skips finished trials.

## 13. Safety

- **Undo journal**: every mutating callable appends `{action, undo, state}`
  to `runs/<id>/undo.jsonl` *before* acting. Undo runs in reverse on every
  exit path. If the runner dies, `ktest recover runs/<id>` replays the
  pending undos. Resources applied to the cluster carry `ktest.io/run=<id>`;
  `ktest recover --sweep-labels` deletes stragglers.
- **Guards**: `max_disrupted` limits concurrent disruption (reboots, through
  the backend or a site action, until the node is Ready again); destructive capabilities
  prompt unless `--yes`; `--dry-run` prints the plan (callables + undos)
  without acting.
- **Preconditions** (`cluster_settled`, `nodes_ready`, `kube_proxy_programmed`)
  must hold before a scenario starts; **abort conditions** (e.g. more than
  `max_disrupted` nodes NotReady) stop a run and undo.
- **Reboot contract**: a reboot fails unless the boot ID changed; the engine
  never "assumes" a reboot happened.
- **Verdicts come from state**: a wait that times out produces `fail` with the
  observed state, never a success message.
- **Nothing temporary survives a reboot**: agent files live on tmpfs; any
  node change that must survive a reboot is only allowed through a callable
  with an undo.
- **Secrets**: the site file references files, never inline secrets; run
  dirs never contain SSH keys, tokens or Secret contents.
- Every step has a timeout; every SSH command has a timeout.

### 13.1 Health and recovery

Undo reverts what *this run changed*. Recovery brings the system back to a
*usable state* when something went wrong that undo cannot know about: a
node did not come back, a platform claim is stuck, a label is missing. The
motivating case: a lab trial starved beelink, the platform's SSH reconcile
lost its connection and stayed Uncertain, and its claim blocked every later
reboot; undo had cleaned up perfectly.

- **Recipes** live once per site or library, not in tests:
  `@recipe(name, fix=fn)` on a read-only check that returns a problem
  description or None. The site file lists recipe files under `health:`.
- **Fix, then verify**: a fix runs at most once per occurrence, then the
  check runs again; only a clean check counts as fixed. No retry loops.
  `--dry-run` checks without fixing.
- **When**: before every scenario (a problem that is not fixed means the
  scenario does not run and errors), and after a failed or errored one.
  After a failure the order is: collectors (capture the broken state), the
  scenario's own `@scenario(recover=fn)` (what only it knows how to put
  right), the recipes, then undo. `ktest health` runs the recipes alone.
- **Recorded**: `health` events in the timeline, a `health` section and
  `health_broken` in verdicts.json. Recovery never turns a failed run into a
  pass, and a sweep stops while `health_broken` is set.

## 14. Results

```
runs/2026-11-14T10-21-03Z-reboot_recovery-a1b2/
  run.json            scenario, params, site digest, ktest version, git commit, start/end
  params.json
  verdicts.json       checks with severity, verdict, evidence pointers
  junit.xml           for CI
  timeline.jsonl      every event (engine, k8s watch, agent, journal) in UTC with source and node
  series/*.om         time series in OpenMetrics text (samplers, scraped metrics)
  probes/<node>/...   point-in-time dumps (iptables-save, tc, fdb, ...)
  collect/<node>/...  journals (monotonic + UTC), pods, events, node yaml
  undo.jsonl
  log.txt             engine log incl. streamed ansible output
  report.html         self-contained (inline JS/CSS): verdicts, timeline, charts, tables
```

**Clocks**: the agent reports boot time, monotonic and wall clock; the engine
measures per-node offset at SSH/agent connect, so node monotonic journal times
map onto one UTC timeline with a known error bound.

**Prometheus/Grafana**: optional remote write during the run. `ktest serve
runs/` converts the `series/*.om` files into a TSDB with `promtool tsdb
create-blocks-from openmetrics` and starts Prometheus + Grafana (docker
compose) with bundled dashboards over all runs. From a container, run `serve`
on the host against the bind-mounted `runs/`, or publish the port. The static
`report.html` covers the no-docker case. (Open question, section 17.)

## 15. Repository layout and bootstrap

```
ktest/
  ktest                    # bash wrapper: fetch pinned release (sha256) into .cache/, exec it;
                           # KTEST_DEV=1 or a Go toolchain -> go build instead
  cmd/ktest/               # main: run, sweep, report, compare, recover, serve, init, doctor, agent, mesh
  internal/engine/         # run lifecycle, RPC server, undo journal, guards, params/sweeps
  internal/site/           # site file, discovery, ansible inventory import
  internal/backend/{ssh,ansible,kube}/   # later: local, exec, ipmi
  internal/agent/          # samplers and probes (node side)
  internal/mesh/           # traffic endpoint and matrix logic
  internal/load/           # templated object creation, QPS/burst, churn, lifecycle tracking
  internal/observe/        # observer hub, timeline, series writer
  internal/packs/{flannel,cilium,kubeproxy,multus,metallb,coredns}/
  internal/report/         # verdicts, html, compare
  sdk/python/ktest/        # Python SDK, standard library only
  hack/kind.sh             # `make kind`: throwaway kind cluster with SSH-able nodes
  scenarios/               # built-in scenarios (section 9)
  templates/               # load templates (pause pods, services, hostPort pods, ...)
  plugins/                 # example exec plugins
  deploy/                  # agent DaemonSet, mesh DaemonSet, RBAC, Grafana dashboards
  docs/
```

Runtime dependencies on the runner: bash, curl, ssh, python3 (all in the
homelabc image). `ansible-playbook` only for Ansible callables. No kubectl
needed. Releases: static linux/amd64 and arm64 binaries + agent image, built
by CI on tag.

## 16. Proof of concept: the Flannel lab trials

The first scenarios are the Flannel lab trials of 2026-11-12/13 (the
`run-batch.sh` era: 88 measured reboots of beelink, 63 condition combos), doing
exactly what each trial did (same steps, order, timings, measurements). The 20
final-v14 combinations are one table and one scenario (2026-12-07, replacing a
file per combination):

- `scenarios/flannel/trial.py --set case=<name>`: runs one case and checks it.
- `scenarios/flannel/lib/flannel/`: `cases.py` (each case: question, lab label,
  `Conditions`), `conditions.py` (the label parts as named options, the chaos
  actions as `Chaos` byte for byte from trial.sh, `apply()` in trial.sh's
  order, switching off the earlier experiments the final trials never used),
  `reboot.py` (`Trial`: `set_up` = trial.sh's conditions and background
  disruptions, `reboot` = ab-scale.sh's settle/programmed, reboot, recovery
  with the STALL rule, `measure` = measure-boot.sh, end state and metrics),
  `background.py` (late, kpdel, earlydel, churn with their timings),
  `report.py` (collect-run.sh, measure-boot.sh and cni-trace-summary.sh
  unchanged, summarize-run.sh, the end-state line, sampler summaries),
  `load.py` (gen-load.sh, hostport-ds.yaml).
- `lab_sequence.txt` + `run_lab_sequence.sh`: the lab's order with the
  between-batch `lab_steps/`; `tools/compare_lab.py` checks the runs against
  the lab's.
- Experiment plays get no undo, as in trial.sh: every trial sets every
  experiment and the node stays as the last trial left it. Only the
  `lab/flannel` node label (late Flannel) has an undo.
- Lab paths and the reboot path are site settings (`vars.flannel`, an `exec`
  reboot backend running the operator's `system_operations.py reboot` path),
  in `lab-data/ktest-site/`; the private startup scripts stay out of git.
- On top, without changing the trial: checks, metrics for `ktest compare`,
  and the samplers from before containerd in the new boot.

Not ported yet: the Nov 6 trials (driver.sh era), `freeze_stress`, and the
scale/Service generators as their own scenarios.

## 17. Stage: node and cluster audits

Typed, reusable checks for "is EVERYTHING up" after a reboot, a rollout or
any scenario. Each audit reads state with plain commands or the API and
returns the data as a result whose `expect_*` methods record checks with
evidence (§17.1). They live as methods on the object they concern (e.g.
`node.units().expect_order(...)`, `node.tc().expect(...)`), not in a separate
module. The table names them by what they check:

| Audit | What it verifies | How |
|---|---|---|
| `pods(selector / namespace / name / node, ...)` | the selected pods exist, phase Running, every container ready, restarts under a limit, none Terminating | API (`t.k8s.pods`) |
| `stuck(...)` | nothing stuck: pods Terminating longer than N s, pods Pending/ContainerCreating longer than N s, CrashLoopBackOff, nodes NotReady or SchedulingDisabled, namespaces Terminating, objects held by finalizers | API |
| `units(node, active=[...], not_failed=[...], order=[(a, b), ...])` | systemd units came up, none failed, and in the right order (a active before b started) | `node.boot_timeline` (systemd monotonic timestamps) |
| `files(node, exist=[...], absent=[...], newer_than=...)` | files present/absent, written after a milestone | `stat` |
| `interfaces(node, expect=[{name, kind, vlan_id, parent, state, addresses, mtu}])` | e.g. a set of VLAN interfaces is programmed and UP with its addresses | `ip -j -d link`, `ip -j addr` |
| `tc(node, expect=[...])` | see §17.3 | `tc -j -s`, `bpftool net -j` |
| `journal(node, units, present=[...], absent=[...], window=(from, to))` | particular log lines appeared (or never did) in a window of the boot | `node.journal` |
| `pod_logs(selector, container, present=[...], absent=[...], since)` | particular lines in a pod's log (and its previous instance) | `t.k8s.logs` |
| `no_lock_backlog(node)` | no iptables contention left: no xtables lock waiters, no iptables/portmap process older than N s, kube-proxy syncing | `xtables_lock` + `cni_exec` samplers, `ps` |
| `cni(node)` | the CNI works on the node, via its pack: Flannel `subnet.env` matches the node's podCIDR, `flannel.1` exists with the expected MTU, the FDB has every other node's VtepMAC, neighbors and routes for every remote podCIDR; Cilium agent health and endpoints | pack probes |
| `datapath(src pod, dst pod or Service)` | traffic as a pod sees it, hop by hop: pod netns route (`ip route get`) -> host veth -> bridge (cni0) -> VXLAN device (encap on udp/8472 to the right remote VTEP, VNI) -> remote node -> remote bridge -> pod; plus the Service path (KUBE-SVC/KUBE-SEP rule counters move, conntrack entry, DNAT target), hostPort path (CNI-HOSTPORT-DNAT), egress MASQUERADE, rp_filter/ip_forward/bridge-nf sysctls, MTU without fragmentation | `ktest mesh` traffic + per-hop interface/rule counters before/after, `ip route get`, `conntrack -L`, `bridge fdb`, `iptables -nvxL`/`nft -j` counters |
| `dns(...)` | CoreDNS works: pods Ready and endpoints present, `kubernetes.default`, Service and headless FQDNs, reverse lookups, external names through the upstream, from a pod on every node, latency, no SERVFAIL/timeouts | `ktest mesh` resolver probes, API |

A built-in `post_boot` scenario composes them, for "I reboot; when the node is
back, verify certain pods came up, the CNI works, there is no iptables/portmap
backlog, these tc rules and files exist, these units started in this order and
none failed, these interfaces are programmed": its expectations are given as
params or a small YAML file next to the site.

### 17.1 One platform shape (how new capabilities are added)

New capabilities extend the objects tests already hold. They don't add
parallel APIs:

- **Objects**: `Node` (from `t.nodes`), `Pod` (from `t.k8s.pods()`), `Test`.
  A capability is a method on the object it concerns.
- **Actions and measurements return a result object**, and the result
  carries the judgement as `expect_*` methods that record checks with
  evidence. Existing examples: `node.reboot()` returns a `Boot`;
  `reboot_and_watch` returns a `MeasuredReboot` with `expect_recovered()`;
  `Trial.reboot()` returns a `TrialResult`. Reading and judging stay
  separate, so a test can also just record the numbers.
- **Chains read as sentences**, building a request before running it:
  `pod.probe(other).via("eth1").size(1450).run().expect_reachable()`.
  Each step returns a value object; nothing runs until `run()`.
- **Everything else is reused**: `exec`/`read` (dry run, sudo, timeouts),
  undo for anything installed, `t.background` for things that run alongside,
  `collect`/`artifact` for evidence, `t.metric` for numbers.
- **A new module only when no existing object owns the concept.**

### 17.2 Network checks (on `Node` and `Pod`)

Decided with the user, 2026-11-14. Nothing here knows about a CNI, a site or
a test. Built (`ktest/net.py`, examples `pod_connectivity`, `vlan_connectivity`,
`tc_rules`): endpoints, ICMP probes with via/size/count, reachable/unreachable/
path/MTU/loss/latency, `node.tc()`. Not built, on purpose, until a real
failure needs it: TCP/UDP probes, `.trace()`, throughput, a mesh helper.

- **Both ends are endpoints.** `Pod` and `Node` (its host netns) share one
  small interface: `run(cmd)`, `interfaces()`, `route_to(ip)`. A pod is
  entered with `nsenter` from its node: crictl gives the sandbox pid, and the
  node's own tools (ip, ping, tcpdump, tc; iperf3 optional) run inside the
  pod's netns. That works for any pod, distroless included; `ktest doctor`
  lists missing tools. Host VLAN subinterfaces, Multus secondary networks
  and SR-IOV VFs are all "an interface in an endpoint's netns", so one probe
  covers all three. Sources are pods and a node's host netns.
- **`src.probe(dst)`** builds a probe: `.via(ifname)`, `.port(proto, n)`,
  `.size(bytes)` (DF set), `.count(n)`. `.run()` returns a `ProbeResult` with:
  - `expect_reachable()`, checked from both ends;
  - `expect_unreachable()`, for isolation ("must not reach", e.g. across VLANs);
  - `expect_path(out="eth1.200", vlan=200, src=ip, arrives_on="eth1")`, path
    correctness, including that the reply came back the same way (catches
    asymmetric routing);
  - `expect_mtu(n)`, path MTU both ways: VXLAN costs 50 bytes and a VLAN tag 4,
    and a mismatch black-holes large packets while ping still works;
  - `expect_loss(below=...)` and `expect_latency(p99_below=...)`.

  Path and MTU checks need the far end observed: the probe starts a
  short-lived listener and a capture in the destination's netns, and removes
  them at cleanup. Throughput (`.throughput()`, iperf3) is recorded only as a
  metric unless the test passes a floor: homelab throughput is too noisy for
  a built-in line.
- **`ProbeResult.trace()`** gives the hop-by-hop view of the same marked
  probe: tcpdump at every hop on both nodes (pod veth, bridge, VXLAN device
  with the inner packet, uplink, far end). It lists each hop with the
  headers seen there (VLAN tag, encap outer/inner, VNI) and where the probe
  was last seen if it got lost. Kernel drop reasons (pwru) and long rolling
  captures are later options.
- A mesh (every pod to every pod) is a loop over these in a test or a small
  helper. It is not its own engine.

### 17.3 tc rules (`node.tc()`)

The motivating case is a regression after an OS upgrade (Ubuntu to Debian,
same cluster): a hardware-offloaded rule was no longer valid on the newer
kernel. `node.tc(dev="enp1s0*")` reads `tc -j -s -d qdisc/filter show` (in
any endpoint's netns; the real case is the host) and returns a `TcState`:

- `expect(spec)`: the expected qdiscs and filters (kind, handle, key match
  fields, actions) and their flags. `skip_sw`/`skip_hw` must be as stated,
  and `in_hw` must be set where offload is expected; `not_in_hw` or
  `in_hw_count 0` fails. It reports missing, extra and different entries,
  with the raw JSON as evidence.
- `counters()`: read before and after a probe, so a test can check that the
  rule actually matched (hardware counters for offloaded rules). A rule that
  exists but never matches is a silent failure too.
- No homelab component programs tc today. The checker is developed against
  rules a test installs on beelink, with undo (allowed by the user), and on
  kind with software-only rules.

## 18. Roadmap

1. **Skeleton** (done): wrapper, site + discovery, `doctor`, `init`,
   `recover`, RPC + typed Python SDK, undo journal, ssh/ansible/kube/exec
   backends, results dir, verdicts, `make kind`.
2. **Agent + Flannel PoC** (in progress): ktest-agent samplers (done:
   `xtables_lock`, `cni_exec` with the proc connector, `pressure`,
   `kube_proxy`), observations across reboots with the one-boot sampler
   (done), journal/boot-timeline helpers (done), the 63 Nov 12/13 trials
   (written; being validated on beelink), then `ktest sweep` + `compare`, the
   Nov 6 trials, `freeze_stress`, the scale/Service generators.
3. **Audits** (section 17): `ktest.audits` and the `post_boot` scenario.
4. **Mesh**: `ktest mesh` endpoint, matrix, MTU, services, DNS,
   continuous-probe, the `datapath` audit.
5. **Load**: templates, QPS, lifecycle breakdown, bottleneck report,
   density/burst/churn scenarios.
6. **Report**: HTML timeline and charts, `serve` with Grafana.
7. **More packs**: multus, metallb, coredns; cilium when it lands.

## 19. Open questions

- **Grafana from a container**: is `serve` on the host against a
  bind-mounted `runs/` acceptable, or should the homelabc container publish a
  port? Or remote-write into the cluster's existing Prometheus only?
- **Release hosting**: where the wrapper downloads binaries from (GitHub
  releases vs a URL in the site file for air-gapped use).
- **Multi-cluster**: one site = one cluster for now; worth more?
- **Licensing / publishing**: private repo or public?
