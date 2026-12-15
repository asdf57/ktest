# The tests

This directory has the tests of this repository. For how to write and run a
test, see the [main README](../README.md).

| Directory | Tests |
|---|---|
| [`cluster/`](#cluster) | Kubernetes sanity tests |
| [`portmap/`](#portmap) | the portmap pile-up tests (v0.8.6 and v0.8.7) |
| [`portmap_installed/`](#portmap_installed) | the portmap pile-up tests on the portmap that is installed (v0.8.7) |
| [`examples/`](#examples) | examples of the ktest features |
| [`flannel/`](#flannel-boot-trials) | the Flannel boot trials of the lab |

## cluster

The tests in `cluster/` take no params. Each test selects its nodes from the
inventory groups (`coords`, `infra`, `workers`). Thus `ktest run scenarios/cluster`
needs no `--set`. A unit test makes sure of this.

`smoke.py`, `pods.py` and `daemonset.py` have `parallel=True`: each uses its own
namespace. `cordon.py` runs alone, because the other tests see the cordoned node.

| File | What it checks |
|---|---|
| `smoke.py` | each node answers through SSH, and the API accepts an object |
| `pods.py` | pods start, run and stop |
| `cordon.py` | a cordoned node gets no new pods until it is uncordoned |
| `daemonset.py` | a DaemonSet runs one pod on each node |
| `pod_connectivity.py` | pods on different nodes reach each other (loss, latency, path), and the MTU of each pod fits the path |

## portmap

| File | What it checks |
|---|---|
| `portmap_v086_delete.py`, `portmap_v087_delete.py` | many pods stop without a pile-up of portmap processes on the xtables lock |
| `portmap_v086_reboot.py`, `portmap_v087_reboot.py` | after a reboot, many pods start again without this pile-up |

v0.8.6 fails and v0.8.7 passes. The tests need no params. Each test selects the
first node of the `workers` group.

The tests install a portmap version on the node. They add Services until the
cluster has 25,000, and they start up to 100 pods on the node. The reboot tests
reboot the node. Thus these tests take several minutes each, and they change
the cluster while they run. Each test cleans up at its start and at its end: it
restores the original portmap, sets the CNI label again, and deletes the namespace
`ktest-portmap`.

The reboot tests take two optional params. `reboot_command` is a command that reboots the
node (default: `systemctl reboot` through SSH). `cni_hold_label` is the node
label that the CNI DaemonSet needs, for example `lab/flannel=yes`. Without it,
the result of the v0.8.6 reboot test depends on chance. `scenarios/lib/portmap.py`
describes the problem and the results on the lab node.

```sh
uv run ktest run scenarios/portmap --site <site> --set cni_hold_label=lab/flannel=yes   # all four
uv run ktest run scenarios/portmap/portmap_v086_delete.py --site <site>                # one test
```

## portmap_installed

| File | What it checks |
|---|---|
| `portmap_installed_delete.py` | many pods stop without a pile-up of portmap processes on the xtables lock |
| `portmap_installed_reboot.py` | after a reboot, many pods start again without this pile-up |

These are the v0.8.7 tests of `portmap/` without the install. They use the
portmap that is installed on the first node of the `workers` group. If that
portmap is not v0.8.7, the test stops before it adds the load. The load, the
checks, the params and the cleanup are the same as in `portmap/`.

```sh
uv run ktest run scenarios/portmap_installed --site <site> --set cni_hold_label=lab/flannel=yes
```

## examples

The tests in `examples/` show the ktest features. Most of them take params
(for example `node`, `mtu` or `dev`). Give them with `--set`. If a param is
missing, ktest stops before the first test and names the param.

| File | What it checks |
|---|---|
| `restart_kubelet.py` | a node and its pods recover after a kubelet restart |
| `vlan_connectivity.py` | the same VLAN connects, and different VLANs stay isolated |
| `tc_rules.py` | a tc rule is accepted, programmed, and matches traffic |
| `observe_pods.py` | node samplers (xtables lock, CNI runs, pressure) while pods start and stop |
| `observe_reboot.py` | the node samplers record each boot: a reboot by the test and a reboot that ktest-api does not start |
| `kubelet_config.py` | the kubelet starts again with a changed config file, and a sysctl change applies (cleanup to known good values) |

## Flannel boot trials

`flannel/trial.py` reboots the lab node with the conditions of one case. It
checks that all pods on the node run again, that Flannel does not stop, and that
the startup script leaves no files or processes.

```sh
uv run ktest run scenarios/flannel/trial.py --set case=kill_hold_script --site <lab site>
uv run ktest run scenarios/flannel/trial.py --set case=kill_hold_script --set script=v13 --site <lab site>
```

`flannel/pod_mtu.py` checks that the pods on the Flannel nodes have the MTU of
Flannel VXLAN (the constant `MTU = 1450`). It needs no params:

```sh
uv run ktest run scenarios/flannel/pod_mtu.py --site <lab site>
```

`lib/flannel/cases.py` lists the cases. `lib/flannel/conditions.py` sets the
conditions with the experiment plays of the lab. `lib/flannel/__init__.py`
describes the startup script. `conditions.Lab` has the lab node and the lab
paths.
