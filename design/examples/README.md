# Sketches of the target design

These files show how tests look after the planned change (ktest-api `DESIGN.md`, and the ktest
part that follows). They do not run today: they use calls that do not exist yet. `make test` and
`ktest run` do not read this directory. When the change is complete, the sketches replace the
tests in `scenarios/`, and this directory goes.

| Sketch | Shows |
|---|---|
| `cordon.py` | `@test.cleanup`, a `Handle` from `node.cordon()` and `handle.undo()` in the body, the test's own labels, a parallel body (`NodeGroup.run`) |
| `observe_reboot.py` | samplers across a cold boot (OSB) and a reboot from an Ansible play, the metrics of each boot, the test's own check of the other nodes before a reboot |
| `tc_rules.py` | `sudo=True` where the test needs root, an idempotent cleanup with a shell condition |
| `kubelet_config.py` | `replace_file` with `handle.undo()`, `node.restore_file()` in the cleanup, a known good value, a call of the cleanup at the start of the body |

## The rules that the sketches follow

- **ktest-api records nothing and undoes nothing.** A change returns a `Handle`. The test calls
  `handle.undo()` where it wants the old state back.
- **Each test that changes the site has a cleanup.** `@<test>.cleanup` takes the same params. It
  is idempotent: it is correct after any line of the body, if the body never ran, and when it runs
  more than one time. It finds its objects from the params, from `t.run_id`, from selectors, or
  from known good values. It does not use data from the body.
- **ktest runs the cleanup**: after the body, after a failure, after the first Ctrl-C, and in
  `ktest recover <run dir>`. The body can also call it at its start.
- **No guards, no prompts.** A reboot does not ask and does not check other nodes. A test that
  must not have two nodes down checks this itself (`others_ready` in `observe_reboot.py`).
- **No automatic sudo.** `node.run(cmd)` runs `cmd` as the SSH user. `sudo=True` runs it under
  sudo.
- **No added labels.** ktest-api sends the manifest as it is. The test writes its own labels.
- **Observation samples each boot** until its block ends. A reboot from any source (the test, an
  Ansible play, a crash) gives a new segment. No reboot tells the observer.

## A run

1. The body runs.
2. The collectors run.
3. The cleanup of the test runs (`[cleanup]` in the log).
4. ktest removes its own things: the observer units and files on the nodes.
5. ktest writes the verdicts. If the cleanup raises, the status is `cleanup-failed` (exit code 3).

Ctrl-C:

1. The first Ctrl-C stops the body. An API call that runs finishes first. Then the collectors and
   the cleanup run.
2. The second Ctrl-C stops at once: the running call ends, and the cleanup does not continue. Run
   `ktest recover <run dir>`.
3. The third Ctrl-C exits at once.
