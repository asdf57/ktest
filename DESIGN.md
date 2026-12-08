# ktest design

What ktest is, how a run works, and the rules that keep it simple. README.md is the user guide;
this file is for changing ktest itself. It describes what exists, nothing planned.

## 1. What it is

ktest tests a running Kubernetes cluster as a platform: what happens to a node across a reboot,
whether pods schedule, run and go away, whether pods and nodes reach each other, what the
node-level state (iptables, tc, interfaces) looks like. It needs three things: the nodes, SSH to
them, and a kubeconfig.

Tests are Python files (scenarios). The engine does everything a test must not be able to skip:
undo on every exit path, guards on disruptive actions, collectors, and the results.

Not goals: building clusters (Ansible's job; ktest can run a play), conformance testing, being a
long-running service.

## 2. Pieces

```
runner host                                                        nodes
scenario.py ──JSON-RPC, unix socket──► engine (./ktest, Python) ──SSH──► commands, ktest-agent
  (its own process, the SDK)             site, undo journal, guards,        (samplers, Go)
                                         kube REST, ansible, results
                                                    │
                                                    └──REST──► kube API
```

- **Engine** (`sdk/python/ktest/engine/`): the CLI, a run's lifecycle, the RPC handlers, the undo
  journal, SSH (the system OpenSSH client, so `~/.ssh/config`, agents, certificates and jump hosts
  apply), a small kube REST client, Ansible plays, and the results.
- **SDK** (`sdk/python/ktest/`): what tests import (`Test`, `Node`, `Pod`, `Json`, `KtestClient`).
  Every call is one RPC to the engine. Standard library only, so any `python3` runs a test.
- **Test process**: a scenario runs in its own process (`python3 -m ktest.runner run x.py`), so a
  test that crashes, hangs or is killed cannot skip undo or collectors.
- **KtestClient** runs the same engine inside the caller's process for interactive use and
  scripts; closing it (or leaving the `with` block) is the end of the run.
- **ktest-agent** (`cmd/ktest-agent`, `internal/agent`, Go): one static binary copied to a node
  over SSH, for the samplers that must run on the node at sub-second intervals (section 6).

## 3. A run

1. `./ktest run x.py` loads the site file, asks the scenario for its params
   (`python3 -m ktest.runner describe x.py`) and converts `--set` values to their types.
2. The site's health recipes run; a problem that is not fixed means the scenario does not run.
3. The engine opens `runs/<id>/`, starts the scenario process with the socket, and serves its
   calls.
4. When the scenario returns, raises, times out, is interrupted or loses the socket: collectors
   run, then the scenario's own `recover=` (after a failure), then the health recipes (after a
   failure), then the undo journal newest first, then the verdicts are written. The exit code is
   the status: 0 passed, 1 failed, 2 error, 3 cleanup incomplete.

`./ktest sweep` runs scenarios `--repeat` times, interleaved so drift does not bias one variant,
and stops while the system is unhealthy or cleanup is incomplete. `./ktest compare` prints each
metric per scenario over a sweep's runs.

## 4. The site file

```yaml
kubeconfig: ~/.kube/config            # or $KUBECONFIG
ssh: { user: keiichi, identity: ~/.ssh/id_ed25519, become: sudo }   # also certificate, proxy_jump, known_hosts, port
discover: true                         # nodes from the API (name + InternalIP); false: only those listed
nodes:
  - { name: beelink, address: 10.1.1.28, user: root }
guards:
  max_disrupted: 1                     # nodes rebooting (until Ready again) at the same time
  require_confirm: [node.reboot]       # ask on the terminal unless --yes
backends:
  node.reboot: ssh                     # or { ansible: { play: ..., vars: ... } } or { exec: { command: ... } }
ansible: { inventory: /homelab/inventory/inventory.yaml, project_dir: /homelab }
results: { dir: ./runs }
vars: { flannel: { node: beelink } }   # free-form settings for tests: t.settings("flannel", defaults)
health: [health.py]                    # health recipe files
actions: [actions.py]                  # site action files
```

Paths are relative to the site file. Unknown keys are an error. `./ktest init` writes one (from
flags, the API, or an Ansible inventory); `./ktest doctor` checks SSH, sudo, clocks and tools on
every node.

## 5. Safety

- **Undo journal**: every change made through ktest (`node.run(undo=...)`, `t.k8s.apply`,
  `t.k8s.patch(undo=...)`, `t.ansible.play(undo_vars=...)`, agent files, at-boot units) is
  written to `runs/<id>/undo.jsonl` before it happens and undone newest first on every exit path.
  An undo that fails stays pending; `./ktest recover <run dir>` replays what is left. An undo must
  succeed when there is nothing to undo. Objects ktest applies carry `ktest.io/run=<id>`.
- **Guards**: `max_disrupted` refuses a reboot while another node is still disrupted (until
  `wait.node_ready` sees it back); `require_confirm` asks before a reboot unless `--yes`.
- **Reboot contract**: a reboot (backend or site action with `reboots=True`) returns only when the
  node answers with a new boot ID, and fails otherwise. The engine never assumes a reboot happened.
- **Verdicts come from state**: a wait that times out fails with the observed state.
- **Health recipes** (`ktest.health`): read-only checks with an optional fix, listed in the site
  file. A fix runs at most once and counts only if the check is clean afterwards. They run before
  every scenario and after a failed one; `./ktest health` runs them alone. Recovery never turns a
  failed run into a pass.
- Every SSH command and every wait has a timeout. Run dirs never contain keys or tokens.

## 6. Observing nodes

`with t.observe(node, "xtables_lock", "cni_exec", "pressure", "kube_proxy") as obs:` runs agent
samplers on the node for the block:

| Sampler | What |
|---|---|
| `xtables_lock` | holders and waiters of `/run/xtables.lock` from `/proc/locks`, every 100 ms |
| `cni_exec` | every CNI plugin and iptables/nft process: start, end, argv (proc connector; polls `/proc` where that is refused, e.g. in kind) |
| `pressure` | PSI cpu/memory/io and load, every second |
| `kube_proxy` | kube-proxy's own metrics (`:10249`) every 5 s |

The engine copies the agent to a private tmpfs at `/run/ktest` and runs samplers as transient
systemd units capped by `RuntimeMaxSec`. All commands to a node share one OpenSSH master
connection. Across a reboot by ktest, the observation continues: the running segment is pulled,
and a one-boot unit (ordered before containerd and kubelet, removed by undo) samples the new boot
from its start. Each boot is a segment; times are seconds since boot, like the journal's.

Point-in-time state (interfaces, tc, routes, units, journals, files) is read with plain commands
over SSH from the SDK, not with agent code.

## 7. A run directory

```
runs/<UTC time>-<scenario>-<id>/
  run.json  params.json  site.yaml
  verdicts.json      status, checks (verdict, severity, node, evidence), errors, health
  metrics.json       t.metric numbers
  junit.xml
  timeline.jsonl     every event, UTC, with source and node
  log.txt            the engine log, including streamed Ansible output
  undo.jsonl         the undo journal
  collect/<node>/    collector output (journals, cluster pods/nodes/events)
  series/<node>/     raw sampler records
  artifacts/         t.artifact files
```

## 8. Adding to ktest

- Add something only when a test needs it now. Anything nothing calls is removed.
- A capability is a method on the object it concerns (`Node`, `Pod`, `Test`, `t.k8s`, `t.wait`).
  An action or measurement returns a result; judging it records checks (`expect_*` methods, or
  `t.check`), so a test can also just record numbers.
- Code one family of tests needs lives next to them (`scenarios/flannel/lib/flannel`), not in the
  SDK.
- Every test is typed and passes `ty` (`make typecheck`). `make test` also runs real `ktest run`s
  against fake nodes (`sdk/python/tests/test_run.py`); `make kind` gives a throwaway cluster.
