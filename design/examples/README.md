# Sketches of the target design

These files show how tests look after the planned change (ktest-api `DESIGN.md`, and section 9 of
ktest `DESIGN.md`). They do not run today: they use calls that do not exist yet. `make test` and
`ktest run` do not read this directory. When the change is complete, the sketches replace the
tests in `scenarios/`, and this directory goes.

| Sketch | Shows |
|---|---|
| `cordon.py` | the clean steps at the start and at the end (in a `finally`), a fixed namespace name, a `Handle` from `node.cordon()` and `handle.undo()` in the body, the test's own labels, a parallel body (`NodeGroup.run`) |
| `observe_reboot.py` | samplers across a cold boot (OSB) and a reboot from an Ansible play, the metrics of each boot, the test's own check of the other nodes before a reboot, a start state that the test makes sure of |
| `tc_rules.py` | `sudo=True` where the test needs root, an idempotent clean function with a shell condition |
| `kubelet_config.py` | `replace_file` with `handle.undo()`, `node.restore_file()` in the clean function, a known good value, a cleanup step with no `finally` |

## The shape of a test

```python
NAME = "ktest-cordon"                  # fixed names: from the test, never from a run ID or a time

def clean(t, ...):                     # idempotent: remove this test's resources, set the good state
    ...

@scenario(params=PARAMS)
def cordon(t, ...):
    with t.step("clean up leftovers"):
        clean(t, ...)                  # an earlier run can have stopped halfway, or been killed
    try:
        ...                            # the test
    finally:                           # optional: also clean after an exception or the first Ctrl-C
        with t.step("cleanup"):
            clean(t, ...)
```

## The rules that the sketches follow

- **A test is idempotent.** It cleans its own resources at its start, runs, and cleans again at its
  end. If a run fails or stops, the next run starts by removing what is left.
- **Fixed names.** A resource name comes from the test (`ktest-cordon`). It has no run ID, UUID or
  time in it. Thus the next run finds the leftovers.
- **A test cleans only its own resources**, selected by its own names and labels.
- **Known good values.** A clean function sets the good value (`SYSCTL_GOOD`), or uses
  `restore_file()`. It uses no data from an earlier run.
- **ktest-api records nothing and undoes nothing.** A change returns a `Handle`. The test calls
  `handle.undo()` where it wants the old state back in the body.
- **No guards, no prompts.** A reboot does not ask and does not check other nodes. A test that
  must not have two nodes down checks this itself (`others_ready` in `observe_reboot.py`).
- **No automatic sudo.** `node.run(cmd)` runs `cmd` as the SSH user. `sudo=True` runs it under
  sudo.
- **No added labels.** ktest-api sends the manifest as it is. The test writes its own labels.
- **Observation samples each boot** until its block ends. A reboot from any source (the test, an
  Ansible play, a crash) gives a new segment.
- **Check the idempotence:** run a new test two times in a row on a temporary cluster
  (`ktest run x.py --repeat 2`). The second run passes only if the clean steps work.
