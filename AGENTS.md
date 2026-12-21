# AGENTS.md

These are the rules of the owner for work on ktest. Obey all of them. If a rule
and a request do not agree, ask the owner.

## 1. Scope of ktest

- Keep ktest lean. Add a feature only when a test needs it now.
- If a part looks like it does something but has no real effect, remove it.
  Examples: a parameter that nothing reads, a layer that keeps parity with deleted
  code, documentation of a feature that does not exist.
- Prefer to delete code. Do not keep code "for later".
- Do not add a feature only because it is possible. Propose a feature only when
  a real failure or a real test needs it.
- Keep ktest generic. Do not tie the SDK to the lab, to Flannel or to one site.
- Follow the style of Go: no hidden control flow, simple constructs, code that states its intent.
  Little happens behind the scenes.

## 1a. ktest-api is a mechanism

ktest-api is a general API for actions on a site (Kubernetes, nodes, Ansible, registries,
products). ktest is one consumer of it. ktest-api has no opinions:

- Do exactly what the caller asks. The manifest and the command of the caller go out as they are.
- No hidden control flow. A call does what its name tells, and nothing more.
- No automatic cleanup. A change returns a `Handle` with the old state. Nothing undoes a change
  unless the caller calls `handle.undo()`.
- No added data: no labels, annotations or names of a consumer on the objects of the caller.
- No guards unless the caller turns them on with `Limits`. The caller selects the values. ktest-api
  enforces them. ktest-api never adds a guard by itself.
- No policy: no confirmations, no health checks, no retries. A consumer writes its policy as code
  before its call.
- No callbacks: ktest-api calls no code of the consumer at its own events.
  It calls only the function that the caller gives for that call, for example `node.reboot(via=...)`
  and `wait.until(fn)`.
- ktest-api logs with the standard `logging` module (the logger "ktest_api").
- No sudo unless the caller asks (`sudo=True`). A question uses sudo by default only when a normal
  SSH user cannot read the data. A method that needs root for its own work uses sudo. Its docstring
  tells this.
- ktest-api installs no signal handler. Ctrl-C is a normal `KeyboardInterrupt`.
- The design is in `DESIGN.md` of ktest-api.

## 2. API design

- Put a method on the object that it concerns: `Node`, `Pod`, `Test`, `t.k8s`,
  `t.wait`.
- An action or a measurement returns a result. A check (`t.check`) judges a
  result.
- Make platform features generic. A feature must be useful to all tests, not
  only to the test that caused it.
- Give wrappers only for core API operations, for example `t.k8s.create_namespace()`,
  `t.k8s.set_labels()`, `t.k8s.scale()`. Do not add builders for test objects, for
  example a pause pod function.
- A wrapper must not replace the general call. `t.k8s.apply(...)` with a full
  manifest must always work.
- A wrapper must be simpler than the call it replaces. If it is clumsy, do not
  add it.
- Do not add a special function when a step and the existing waits can do the
  same work. Example: a preflight is a step with `t.wait` calls, not a
  `t.preflight` function.
- A change returns a `Handle` with the old state. Do not record or undo a change
  automatically.
- Put the start of a reboot in code: `node.reboot(via=<function>)`. Never select
  it in the site file.
- Put the methods of another system (a product, an inventory API, a BMC) in a client:
  a plain class whose constructor takes its settings and whose methods take the node
  (`ktest_api.osb`, `ktest_api.shields`).
- Put the code of one test family next to those tests (`scenarios/<family>/lib/`),
  not in the SDK.

## 3. Questions, actions and errors

Each public function or method is a question or an action. Its name tells which.

Questions:

- A question asks about the state and changes nothing. Name it with `is_`,
  `has_`, an adjective or a noun: `has_file()`, `reachable()`, `file()`,
  `pods()`.
- A question returns the answer. "No" and "not there" are answers: return
  `False` or `None`. Do not raise for them.
- A measurement is a question. It returns the data, also when the data shows a
  failure. A check judges the data.

Actions:

- An action changes something or waits for something. Name it with a verb:
  `apply()`, `reboot()`, `node_ready()` (in `wait`).
- If an action cannot do its work, it raises an exception. It does not return
  `False`, `None` or an error code in place of the exception.
- If the action returns a value on success, the value is the result of the
  work (for example the new boot), not a status.
- Add a form that does not raise only when many callers expect the failure.
  Use a keyword (`check=False`), not a second function.

Exceptions:

- Each exception of ktest-api is a subclass of `ktest_api.Error`. `except
  ktest_api.Error` catches each ktest-api failure and nothing else.
- Give an exception its own subclass only when a caller must handle it in code.
  Put the data on it as fields (`CommandFailed.result`, `WaitTimeout.result`).
- The message tells what failed, where (the node or the object), and the cause
  (stderr, the API message). The cause must not be empty.
- Keep the original exception: `raise ... from e`.
- Do not catch an exception only to return `None` or `False`.
- Do not use `except` for cleanup. Use `with` or `finally`.
- `KeyboardInterrupt` and ktest's `Cancelled` stop a run. Do not catch them, except to clean
  up and raise them again.
- In the docstring, write each subclass that the function raises and when, for
  example "Raises WaitTimeout if the node is not Ready in time".

## 4. Site file

- The site file configures the ktest platform only: nodes, SSH access, the
  inventory, the results directory.
- Do not put any test settings in the site file. Put the values of a test in its
  code as constants. A value that changes from run to run is a scenario param
  (`--set`).

## 5. Tests and documentation

- Put the quick sanity tests that need no params in `scenarios/cluster/`. Optional params are permitted.
  `ktest run scenarios/cluster` must need no `--set` and must be quick.
- Put slow or disruptive test families in their own directory, for example
  `scenarios/portmap/`.
- A test must not depend on another test. A test passes or fails in the same way
  alone, in any directory scope and in any order.
- A test is idempotent. It cleans its own resources at its start (a step), runs,
  and cleans again at its end (a step, in a `finally` where useful). If a run fails,
  stops or is killed, the next run starts by removing what is left.
- Give the resources of a test fixed names from the test name. Do not use run IDs,
  UUIDs or times in names.
- A test cleans only its own resources, selected by its own names and labels. Its
  clean function sets known good values. It uses no data from an earlier run.
- A test that must not have two nodes down checks the other nodes before a reboot.
  ktest and ktest-api have no reboot guards and no prompts.
- Run a new test two times in a row on a temporary cluster (`--repeat 2`). The
  second run passes only if the clean steps work.
- The scheduler decides only which tests run at the same time. Give a test
  `parallel=True` only if it changes no state that another test can see. The
  default is `parallel=False`: the test runs alone.
- List the tests of this repository in `scenarios/README.md`. Do not list them
  in the main README.
- Add a demo in `demos/` of ktest-api for each new ktest-api feature.
- Document each new feature in the README in the same change.
- Long waits and long loops must show progress: the "still waiting" line of a
  wait (with `status=` where the state is useful), and `t.progress` for a loop.

## 6. Code quality

- All Python code must pass ty (types), ruff check and pylint (lint), and ruff format
  (format). Do not use other tools for these jobs (yapf, black, flake8).
- Use pylint only for the checks that ruff and ty do not have. Examples: cyclic-import,
  attribute-defined-outside-init, super-init-not-called,
  redefined-outer-name. The full list is in `pyproject.toml`.
- ruff check sorts the imports (I001). Fix the order with `ruff check --fix --select I001`.
- Run `make test` after each change. It runs these tools, the unit tests
  with coverage, and real `ktest run` commands against fake nodes. ktest-api has
  the same `make test`.
- Write the unit tests for pytest. pytest runs them in parallel (pytest-xdist), so a
  unit test must not depend on another unit test or on the order.
- Give each ktest command a test in `sdk/python/tests/test_commands.py`. The test runs the
  command as a user does: a process against the fake cluster. A unit test of the parts is not
  sufficient. `test_each_command_has_a_test` fails if a command has no test.
- Fix a ruff or pylint finding. Do not disable a check broadly. A `# noqa: CODE` on one
  line must tell the reason.
- Read raw data (Kubernetes objects, command output, inventory vars) with `.get()`, not with
  `[]` chains: `obj.get("status", {}).get("allocatable", {}).get("pods")`. Check the result.
- Do not define a function inside a function. Put it at module level, and pass the values
  that it needs as arguments. A one-line lambda is permitted.
- Look for code smells in each change: repeated code, a long operation that can
  be a method, shell commands that the SDK already does (for example
  `journalctl | grep` instead of `node.journal.entries()`).
- Test a change on a temporary cluster (`make kind`) before the lab.

## 7. Writing style

Use simple technical English (ASD-STE100 style) for the README, DESIGN, docstrings,
code comments, log lines, check names, commit messages and replies.

- Write short sentences: instructions 20 words or fewer, descriptions 25 words
  or fewer.
- Use the active voice and the simple present tense.
- Write one instruction in each sentence.
- Use one word for one meaning, and the same word for the same thing.
- Write the articles ("the", "a").
- Do not use idioms, humor or filler words.

## 8. Git

- Commit each finished change, then push it to `origin` without asking.
- Do not add a Claude co-author line or other attribution to commits or pull
  requests.
- Do not commit private files: guard scripts, lab data, credentials.
- Get approval from the owner before you make a release tag.
- In the homelab and ansible-roles repositories, commit only when the owner asks.

## 9. Lab and safety

- Enter the lab container with
  `docker exec reboot-lab bash -c 'source /work/env.sh; ...'`. Never use
  `bash -lc`. Do not pipe the `source` command.
- ktest may reboot beelink for tests. Use zima only for read-only work.
- Do not test Flannel fixes on cgroup v2.
- ktest does not check SSH host keys unless the site file sets
  `ssh.strict_host_keys: true` (owner decision, 2026-12-09).
- Do not handle platform credentials: no unseal keys, no `fly login`, no AppRole
  secrets, no API tokens.
- A host restart seals the OpenBao of Concourse (the container `openbao`). Unseal it
  with `docker start -a infra-openbao-bootstrap-1`. Do not read or print the key.
- Do not change the installed ktest in the lab while a test queue runs.
- After a lab test, make sure that the lab is in its start state: original
  binaries, labels, hold script and workloads.
- `pkill -f <pattern>` also matches the shell that runs it. Use the bracket
  form, for example `pkill -f '[k]test run'`.
- Lab IP addresses and user names may go in the public repository.

## 10. Working method

- Monitor long runs actively. Do not stop because of a problem that is not
  related to the task: find the cause and fix it, or report it.
- Continue until the task is complete. When the owner is away, continue with
  the agreed plan, and commit and push each finished step.
- Ask the owner when a decision is theirs. Make the other decisions yourself,
  and tell the owner what you decided.
- Report results exactly. If a test fails, give the output. If you skip a step,
  say so.
