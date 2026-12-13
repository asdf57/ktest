# ktest design

This file is for changes to ktest. It describes only what exists. README.md is the user guide.
Write all documents, comments and commit messages in Simplified Technical English: short
sentences, active voice, present tense, one instruction in each sentence.

## 1. Purpose

ktest tests a running Kubernetes cluster: node reboots, pod scheduling, network paths, and node
state (iptables, tc, interfaces). It needs a kubeconfig and SSH access to the nodes.

A test is a Python file (a scenario). The engine does the work that a test must not skip: undo,
guards, collectors, and results.

ktest does not build clusters, run conformance tests, or run as a service. Ansible builds
clusters, and a test can run an Ansible play. ktest-api, the library under ktest, has an HTTP
server (`ktest-api serve`). ktest does not use it.

## 2. Parts

```
this machine, one process                                                     nodes
scenario.py ──calls──► ktest (uv run ktest)        ktest-api
  (Test, the SDK)      run, results, checks, ──► Engine: site, undo journal, ──SSH──► commands,
                       health, observation        guards, kube REST, ansible          ktest-agent
                                                        │                             (samplers, Go)
                                                        └──REST──► kube API
```

- **ktest-api** (a separate repository, `github.com/asdf57/ktest-api`): the platform. Its engine
  (`ktest_api.engine.Engine`) has SSH, a small kube REST client, Ansible plays and the undo
  journal. Its objects (`Platform`, `Node`, `Pod`, `k8s`, `wait`) call the current engine through
  `call(engine().exec, node=..., cmd=...)`. It knows nothing about tests: the engine reports
  through log, event and confirm functions that its caller gives. SSH uses the OpenSSH client of
  the system. Thus `~/.ssh/config`, agents, certificates and jump hosts apply.
- **ktest engine** (`sdk/python/ktest/engine/`): the CLI, the run lifecycle (`Run` in
  `engine/core.py`) and the results. A `Run` makes an `Engine` and gives it its log, its event
  recorder and the reboot confirmation. `Run.connect` makes the run and its engine current
  (`ktest/_run.py`).
- **ktest SDK** (`sdk/python/ktest/`): `Test` is a `ktest_api.Platform` with the functions of a
  test (checks, metrics, artifacts, collectors, steps, background tasks, observations). The test
  calls go to the current run. Durations are in seconds: the SDK converts "10m" before the call.
- **Errors:** the engine raises `KtestError` or `GuardRefused`. `call` raises `Cancelled` if the
  run stops. Other exceptions from the engine become `KtestError`.
- **One process:** the scenario and the engine run in the same Python process. An interrupt
  (SIGINT or SIGTERM) raises `Cancelled` in the scenario code, at the line that runs. Then the
  engine runs the collectors and the undo journal. Each command and each wait has a timeout. Thus
  a node or a command cannot stop the run. If the process is killed (SIGKILL), the undo journal
  stays on disk, and `ktest recover <run dir>` runs it.
- **CLI** (`engine/cli.py`, click): the built-in commands, and one command for each file in
  `cmd/`. ktest imports a file in `cmd/` only when it needs that command. Thus an error in one file
  does not stop the other commands. A command in `cmd/` gets a ktest-api session (`ktest/cli.py`).
  The wheel copies `cmd/` and `scenarios/` into `ktest/_bundle` (hatchling `force-include`).
  `shipped()` gives the directory in the checkout or in the installed package. A scenario path
  that is not in the current directory is a path in `shipped("scenarios")`.
- **Dependency:** `pyproject.toml` names ktest-api with a git URL (the branch `main`), not a PyPI
  name. `uv.lock` pins a commit. `uv lock --upgrade-package ktest-api --refresh-package ktest-api` takes the newest `main`.
- **ktest-agent** (`agent/`, Go): one static binary. The engine copies it to a node over SSH. It
  runs the samplers that need intervals of less than one second (section 6).

## 3. A run

1. `ktest run x.py` loads the site file. It imports the scenario file, reads the params, and
   converts the `--set` values to the types of the params.
2. The engine opens `runs/<id>/`. The scenario output (print) goes to `log.txt`.
3. The health recipes run. If a problem stays, the scenario does not run.
4. The scenario runs.
5. The scenario ends with a return, an exception or an interrupt. After a failure, the collectors
   and the health recipes run. Then the collectors run, if they did not run before. The engine
   runs the undo journal, newest entry first, and writes the verdicts.

The exit code is the status: 0 passed, 1 failed, 2 error, 3 cleanup incomplete.

With more than one scenario or with `--repeat`, `ktest run` makes a sweep. It runs the scenarios
`--repeat` times in alternating order. Thus a slow change in the system has the same effect on each
scenario. A sweep stops if the system is unhealthy or if the cleanup is incomplete. `ktest compare`
prints each metric for each scenario over the runs of a sweep.

## 4. Site file

```yaml
kubeconfig: ~/.kube/config            # or $KUBECONFIG
ssh: { user: keiichi, identity: ~/.ssh/id_ed25519, become: sudo }   # also certificate, proxy_jump, known_hosts, port
# ssh.strict_host_keys: true checks the host keys against known_hosts. Default: no check.
discover: true                         # true: nodes from the API; false: only the listed nodes
nodes:
  - { name: beelink, address: 10.1.1.28, user: root }
confirm_reboot: true                   # ask on the terminal before a reboot, unless --yes
ansible: { inventory: /homelab/inventory/inventory.yaml, project_dir: /homelab }
results: { dir: ./runs }
health: [health.py]                    # health recipe files
```

ktest reads the site file and removes its own keys: `confirm_reboot`, `results` (default
`./runs`) and `health` (`ktest/engine/site.py`). It gives the other keys to
`ktest_api.engine.site.parse()`. ktest-api does not know the ktest keys. Paths are relative to the
site file. An unknown key is an error. The site file configures ktest
itself. It has no settings for tests: a test gets its values from constants in its code or from
params (`--set`). `ktest init` writes a site file
from its flags, the API, or an Ansible inventory. `ktest doctor` checks SSH, sudo, clocks and tools
on each node.

## 5. Safety

- **Undo journal:** ktest writes each change (`node.run(undo=...)`, `t.k8s.apply`,
  `t.k8s.patch(undo=...)`, `t.ansible.play(undo_vars=...)`, agent files, boot units) to
  `runs/<id>/undo.jsonl` before the change runs. At the end, it undoes the entries, newest first.
  A failed undo stays pending, and `ktest recover <run dir>` runs the pending entries. An undo must
  succeed when there is nothing to undo. Applied objects have the label `ktest.io/run=<id>`.
- **Guards:** ktest reboots one node at a time. It refuses a reboot while another node is down,
  until `wait.node_ready` sees that node. With `confirm_reboot`, ktest asks before a reboot. With
  `--yes`, it does not ask.
- **Reboots:** a reboot has three steps. The engine checks the guards and reads the boot ID
  (`Run.reboot_begin`). The reboot method (a `RebootMethod` subclass in the test) starts the
  reboot. The engine waits for a new boot ID (`Run.reboot_end`). If the boot ID does not change,
  the reboot fails.
- **Verdicts come from state:** a wait that times out fails with the observed state.
- **Health recipes** (`ktest.health`): a check that does not change the system, and an optional
  fix. A fix runs one time. The problem is fixed only if the check finds no problem after the fix. Recipes run before each
  scenario, after a failed scenario, and with `ktest health`. A recovery never changes a failed run
  into a passed run.
- Each SSH command and each wait has a timeout. Run directories never contain keys or tokens.

## 6. Node samplers

`with t.observe(node, "xtables_lock", "cni_exec", "pressure", "kube_proxy") as obs:` runs agent
samplers on the node during the block:

| Sampler | Records |
|---|---|
| `xtables_lock` | holders and waiters of `/run/xtables.lock` from `/proc/locks`, each 100 ms |
| `cni_exec` | each CNI plugin and iptables/nft process: start, end, argv. The source is the proc connector. If the kernel refuses the connector (as in kind), the source is `/proc`. |
| `procs` | the number of the same processes as `cni_exec` (by program and by parent), the orphaned ones (parent 1) and the age of the oldest, each 100 ms. The summary has the peaks of each 5 s, so a pile-up and its trend show. |
| `pressure` | PSI cpu/memory/io and load, each second |
| `kube_proxy` | kube-proxy metrics (`:10249`), each 5 s |

Observation is an extension in `ktest/observe/`, not a part of the engine. It uses only public
calls: `node.run` (with undo), `node.pull`, `Handle.release` and the reboot hooks (`Hooks` in
`t.hooks`). It copies the agent to a tmpfs at `/run/ktest`. Samplers run as transient systemd units
with `RuntimeMaxSec`. All commands to a node share one OpenSSH master connection.

During a reboot by ktest, the observation continues. Before the reboot, the `before_reboot` hook
gets the data of the current boot. A unit for one boot samples the new boot from its start. This unit starts before containerd
and kubelet, and the undo removes it. Each boot is a segment. Times are seconds since boot, as in
the journal.

Other node state (interfaces, tc, routes, units, journals, files) comes from plain commands over
SSH in the SDK, not from the agent.

## 7. Run directory

```
runs/<UTC time>-<scenario>-<id>/
  run.json  params.json  site.yaml
  verdicts.json      status, checks (verdict, severity, node, evidence), errors, health
  metrics.json       t.metric values
  junit.xml
  timeline.jsonl     each event, UTC, with source and node
  log.txt            the engine log, with Ansible output
  undo.jsonl         the undo journal
  collect/<node>/    collector output (journals, cluster pods, nodes, events)
  series/<node>/     sampler records
  artifacts/         t.artifact files
```

## 8. Rules for changes

- Add a feature only when a test needs it now. Remove code that nothing calls.
- Put a method on the object that it concerns (`Node`, `Pod`, `Test`, `t.k8s`, `t.wait`). An action
  or a measurement returns a result. Checks (`t.check`) judge the results. An `expect_*` method returns an
  `Expectation` and records nothing; `t.check` records it.
  Thus a test can record numbers without checks.
- Put the methods of a product or a system in an extension (`ktest_api/ext/` in ktest-api). A node
  extension wraps a node. A cluster extension wraps the API. Put an extension or a reboot method
  that only one family of tests uses next to those tests.
- Put the quick sanity tests with no params in `scenarios/cluster/`. They select their nodes from
  inventory groups (`t.nodes.group("workers")[0]`). Thus `ktest run scenarios/cluster` needs no
  `--set`. Put slow or disruptive test families in their own directory (`scenarios/portmap/`).
- The site file configures ktest only. Put the values of a test in its code as constants, or make
  them params.
- Give wrappers only for core API operations (`t.k8s.namespace`, `t.k8s.label`). The general
  call (`t.k8s.apply` with a full manifest) always works.
- Put code that one family of tests needs next to those tests (`scenarios/flannel/lib/flannel`),
  not in the SDK.
- All Python code passes ty (types), pylint (lint) and yapf (format). `make test` runs all three,
  and `make fmt` formats the code. Each test has types. `make test` also runs real `ktest run`
  commands against fake nodes (`sdk/python/tests/test_run.py`). It measures the coverage
  (coverage.py), also in these subprocesses. It fails below `fail_under` in `pyproject.toml`.
  Raise that value when tests are added. ktest-api has the same `make test`.
- `make kind` makes a temporary cluster. `make kind-api` starts the ktest-api server for it.
- CI (`ci/pipeline.yml`, Concourse) runs `make test` and `make wheel` for each push to `main`. The
  job `ktest-api-main` runs `make test` with the newest ktest-api `main` when ktest-api changes.
