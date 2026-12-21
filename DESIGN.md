# ktest design

This file is for changes to ktest. It describes only what exists. README.md is the user guide.
Write all documents, comments and commit messages in Simplified Technical English: short
sentences, active voice, present tense, one instruction in each sentence.

## 1. Purpose

ktest tests a running Kubernetes cluster: node reboots, pod scheduling, network paths, and node
state (iptables, tc, interfaces). It needs a kubeconfig and SSH access to the nodes.

A test is a Python file with a `@scenario` function. ktest runs the test, the collectors and the
results. It does not change the site behind the test: the test cleans up its own resources. ktest
follows the style of Go: no hidden control flow, simple constructs, code that states its intent.

ktest does not build clusters, run conformance tests, or run as a service. Ansible builds
clusters, and a test can run an Ansible play.

## 2. Parts

```
this machine, one process                                                     nodes
test.py     ──calls──► ktest (uv run ktest)        ktest-api
  (Test, the SDK)      run, results, checks, ──► Platform: SSH,           ──SSH──► commands,
                       observation                kube REST, ansible                  ktest-agent
                                                        │                             (samplers, Go)
                                                        └──REST──► kube API
```

- **ktest-api** (a separate repository, `github.com/asdf57/ktest-api`): the platform, a plain
  client library.
  - `ktest_api.Platform(inventory=..., kubeconfig=..., ...)` gives `nodes` (SSH), `k8s` (a small
    REST client of the API server), `wait` and `ansible`.
  - It is a mechanism with no opinions: no undo journal, no labels, no callbacks.
  - It has no guards unless the caller gives `Limits`. ktest gives no `Limits`.
  - A change returns a `Handle` with the old state. It knows nothing about tests.
  - It logs to the `ktest_api` logger.
  - SSH uses the OpenSSH client of the system. Thus `~/.ssh/config`, agents, certificates and jump
    hosts apply.
  - ktest uses only its public API: no `ktest_api._*` imports.
- **ktest engine** (`sdk/python/ktest/engine/`): the CLI, the site file, the run lifecycle (`Run`
  in `engine/core.py`) and the results.
  - A command opens one `Platform` from the site file, and each run of the command uses it.
  - `Run.attached` makes the run current (`ktest/_run.py`).
  - A log handler sends the log of `ktest_api` and of the test to the terminal and `log.txt`.
  - The engine sets the logger `httpx` to WARNING. Thus the log does not show each HTTP request.
- **ktest SDK** (`sdk/python/ktest/`): `Test` holds the objects of the platform (`nodes`, `k8s`,
  `wait`, `ansible`, `node()`) and the functions of a test (checks, metrics, artifacts,
  collectors, steps, `shell`, background tasks, observations). The test calls go to the current
  run.
  - A duration is a number of seconds or a text such as "10m". ktest-api accepts both.
- **Errors:** ktest-api raises subclasses of `ktest_api.Error`. The
  [ktest-api docs/errors.md](https://github.com/asdf57/ktest-api/blob/main/docs/errors.md) gives the
  error model. A signal raises `Cancelled` (ktest's own, `ktest/_run.py`) in the test code. It
  derives from `BaseException`.
- **One process:** the test and the platform run in the same Python process.
  - A group of parallel runs in a sweep starts one process for each run (`ktest _run-one`).
  - The signals stop the test in steps (section 3).
  - Each command and each wait has a timeout. Thus a node or a command cannot stop the run.
- **CLI** (`engine/cli.py`, click): the built-in commands, and one command for each file in `cmd/`.
  - ktest imports a file in `cmd/` only when it needs that command. Thus an error in one file does
    not stop the other commands.
  - A command in `cmd/` gets a `ktest_api.Platform` (`ktest/cli.py`).
  - The wheel copies `cmd/` and `scenarios/` into `ktest/_bundle` (hatchling `force-include`).
  - `shipped()` gives the directory in the checkout or in the installed package.
  - If a test path is not in the current directory, ktest finds it in `shipped("scenarios")`.
- **Dependency:** `pyproject.toml` names ktest-api with a git URL over SSH
  (`git+ssh://git@github.com/asdf57/ktest-api.git@main`), not a PyPI name.
  - Thus an installation needs an SSH key for GitHub.
  - `uv.lock` pins a commit.
  - `UV_NO_GITHUB_FAST_PATH=1 uv lock --upgrade-package ktest-api --refresh-package ktest-api` takes
    the newest `main`.
- **ktest-agent** (`agent/`, Go): one static binary. ktest copies it to a node over SSH. It
  runs the samplers that need intervals of less than one second (section 6).

## 3. A run

1. `ktest run x.py` loads the site file. It imports the test file, reads the params, and
   converts the `--set` values to the types of the params.
2. The engine opens `runs/<UTC time>-<test>-<id>/`. The output of the test (print) goes to `log.txt`.
3. The test runs: its clean step at the start, its body, and its cleanup step at the end.
4. The collectors run.
5. The engine writes the verdicts. `verdicts.json` has `completed`: true if the test function
   reached its end.

Exit codes and statuses:

| Code | Status | Meaning |
|---|---|---|
| 0 | `passed` | each check passed |
| 1 | `failed` | a check failed, or a background task raised an exception |
| 2 | `error` | the test did not start (the test file, the params or the site has an error) |
| 3 | `stopped` | the test stopped before its end (an exception or a signal): its cleanup may not have run |

Signals (SIGINT, SIGTERM):

1. The first signal: the signal handler raises `Cancelled` in the test at once. An API call that
   runs stops, and its command is killed. Later calls work. Thus a `finally` and its cleanup step
   run.
2. The second signal: the handler raises `Cancelled` again. It stops a `finally` block or the
   collectors.
3. The third signal: ktest exits at once, with 128 + the signal number.

A directory, more than one file, `--repeat` or `--resume` makes a sweep.

- It runs the tests `--repeat` times in alternating order. Thus a slow change in the system has the
  same effect on each test.
- The tests with `parallel=True` run together, at most `--jobs` at the same time.
- A sweep stops after a run with exit code 3, or after a signal.
- A sweep exits with the highest exit code of its runs.
- `ktest compare` prints each metric for each test over the runs of a sweep.

## 4. Site file

```yaml
kubeconfig: ~/.kube/config            # or $KUBECONFIG
kube_context: readonly                # optional: a context of the kubeconfig
ssh: { user: keiichi, identity: ~/.ssh/id_ed25519 }   # user replaces ansible_user
# ssh also has certificate, proxy_jump, known_hosts, connect_timeout and options (more ssh -o options).
# ssh.strict_host_keys: true checks the host keys against known_hosts. Default: no check.
ansible: { inventory: /homelab/inventory/inventory.yaml, project_dir: /homelab }   # required: the nodes
results: { dir: ./runs }
```

ktest reads the site file (`ktest/engine/site.py`) and opens a `ktest_api.Platform` with its
values (`platform_keywords`).

- The nodes are the hosts of the inventory. The inventory is required.
- Without `ssh.identity`, ktest-api uses `$KTEST_SSH_KEY` if it is set, else the SSH config.
- A call with `sudo=True` uses `sudo -n`, unless the SSH user is root.
- Paths are relative to the site file.
- An unknown key is an error. A key that is given twice is an error.
- The site file configures ktest itself. It has no settings for tests: a test gets its values from
  constants in its code or from params (`--set`).
- `ktest init` writes a site file from its flags. `--kubeconfig` (or `$KUBECONFIG`) and
  `--from-ansible-inventory` are required.
- `ktest doctor` checks the API, and SSH, sudo, clocks and tools on each node.

## 5. Tests and safety

- **A test is idempotent.** It cleans its own resources at its start (a step), runs, and cleans
  again at its end (a step). The writer can put the end step in a `finally`. If a run fails, stops
  or is killed, the next run starts by removing what is left.
- **Fixed names.** A resource name comes from the test name (`t.name`). It has no run ID, UUID or
  time. Thus the next run finds the leftovers, also in CI, where the run directory does not
  survive the job.
- A test cleans only its own resources, selected by its own names and labels. A clean function sets
  known good values. It uses no data from an earlier run. ktest adds no labels.
- **No guards and no prompts.** A test that must not have two nodes down checks the other nodes
  before it reboots one.
- **Reboots:** `node.reboot(via=<function>)` reads the boot ID, calls the function to start the
  reboot, and waits for a new boot ID. If the boot ID does not change, the reboot fails.
- **Commands:** `node.run(cmd)` runs as the SSH user. `sudo=True` runs it under sudo.
- **Verdicts come from state:** a wait that times out fails with the observed state.
- Check a new test: run it two times in a row on a temporary cluster (`--repeat 2`). The second run
  passes only if the clean steps work.
- Each SSH command and each wait has a timeout. Run directories never contain keys or tokens.

## 6. Node samplers

`with t.observe(node, "xtables_lock", "cni_exec", "pressure", "kube_proxy") as obs:` runs agent
samplers on the node during the block. The samplers, their records and the summary fields are in
the README ("Node samplers").

Observation is an extension in `ktest/observe/`, not a part of the engine. It uses only public
calls: `node.run` and `node.pull`. All commands to a node share one OpenSSH master connection.

`t.observe` samples each boot until its block ends:

1. At the start of the block, the observer removes the units and the files of an earlier run of
   the test. It copies the agent to `/var/lib/ktest/<test name>/` on the node (on disk).
2. It installs and starts a systemd unit for the observation. The unit starts the samplers now,
   and early in each next boot, before containerd and kubelet.
3. The deadline is `max_duration` after the start, by the clock of the node. The start script
   gives the deadline to the agent (`--until`), and the samplers stop at the deadline in each
   boot. The script does not start the samplers after the deadline.
4. The samplers write one directory for each boot ID. Each file has a maximum size (256 MiB).
5. At the end of the block, the observer disables the unit, pulls the directories, and removes the
   files. Each boot is a segment.
6. The observer summarizes the records of each sampler for each boot. A summary is a typed class
   for its sampler, for example `LockSummary`. Its `raw` field has the summary as a dict.

Thus a reboot from any source (the test, an Ansible play, a crash) continues the observation. No
reboot needs to tell the observer. Times are seconds since the boot, as in the journal.

Other node state (interfaces, tc, routes, units, journals, files) comes from SSH commands of the SDK,
not from the agent.

## 7. Run directory

```
runs/<UTC time>-<test>-<id>/
  run.json  params.json  site.yaml
  verdicts.json      the status, completed, the checks (verdict, severity, node, evidence), errors
  metrics.json       the values from t.metric
  junit.xml
  timeline.jsonl     each event, in UTC, with the source and the node
  log.txt            the engine log, with Ansible output
  collect/cluster/   the nodes, the pods and the events of the cluster (JSON)
  collect/<node>/    the output of the collectors of the test (t.collect)
  series/<node>/     the sampler records: o<id>/<boot id>/ for each observation and boot
  artifacts/         the files from t.artifact
```

## 8. Rules for changes

- Add a feature only when a test needs it now. Remove code that nothing calls.
- Put a method on the object that it concerns (`Node`, `Pod`, `Test`, `t.k8s`, `t.wait`). An action
  or a measurement returns a result. Checks (`t.check`) judge the results. Thus a test can record
  numbers without checks. An `expect_*` method returns an `Expectation` and records nothing.
  `t.check` records it.
- Put the methods of a product or a system in a client: a plain class whose constructor takes its
  settings and whose methods take the node (`ktest_api.osb`, `ktest_api.shields`). Put a client or
  a reboot start function that only one family of tests uses next to those tests.
- Put the quick sanity tests with no params in `scenarios/cluster/`.
  - They use all nodes, or the nodes of an inventory group (cordon: the first `infra` node).
  - Thus `ktest run scenarios/cluster` needs no `--set`.
- Put slow or disruptive test families in their own directory (`scenarios/portmap/`).
- The site file configures ktest only. Put the values of a test in its code as constants, or make
  them params.
- Give wrappers only for core API operations (`t.k8s.create_namespace()`, `t.k8s.set_labels()`,
  `t.k8s.scale()`). The general call (`t.k8s.apply` with a full manifest) always works.
- Put code that one family of tests needs next to those tests (`scenarios/flannel/lib/flannel`),
  not in the SDK.
- Checks (`make test`):
  - All Python code passes ty (types), ruff check and pylint (lint), and ruff format (format).
  - pylint does only the checks that ruff and ty do not have.
  - `make fmt` formats the code.
  - Each unit test has type annotations.
  - pytest runs the unit tests in parallel (`-n auto`, pytest-xdist).
  - `make test` also runs real `ktest` commands against fake nodes (`sdk/python/tests/test_run.py`,
    `sdk/python/tests/test_commands.py`).
  - coverage.py measures the coverage, also in these subprocesses.
  - The check fails below `fail_under` in `pyproject.toml`. Raise that value when you add tests.
  - ktest-api has the same `make test`.
- `make kind` makes a temporary cluster.
- CI (`ci/pipeline.yml`, Concourse) runs `make test` and `make wheel` for each push to `main`. The
  job `ktest-api-main` runs `make test` with the newest ktest-api `main` when ktest-api changes.
