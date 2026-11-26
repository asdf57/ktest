"""Does CPU starvation plus heavy lock contention still recover with a hostPort DaemonSet pod on the node?

The trial:
- Flannel and Multus reach the API server directly (not through the kubernetes Service)
- one backend Deployment is rolling-restarted every 5 s for the whole trial
- 128 CPU hogs for 10 min
- 200 xtables lock contention loops
- a hostPort DaemonSet pod on the node
- 80 hostPort pods

Expected: every pod on the node Running again, as in the lab's final-v14 runs (93 and 100 s after the reboot).

Lab runs with this combination (label `envapi-dshp-hog128-h200-c5-hp80`):
- t289 (2026-11-13 15:50, final v14): all pods Running 93 s after the reboot; Flannel 13 s after kubelet
- t321 (2026-11-13 18:27, final v14): all pods Running 100 s after the reboot; Flannel 25 s after kubelet
"""

from flannel import REQUIRES, SCRIPT, Conditions, Trial

from ktest import Test, scenario

CONDITIONS = Conditions(
    api_endpoint_direct=True,
    endpoint_churn_every=5,
    hostport_pods=80,
    lock_contention_loops=200,
    cpu_hog_loops=128,
    hostport_daemonset=True,
)


@scenario(requires=REQUIRES, params=SCRIPT)
def cpu_hog_128_heavy_lock_contention_hostport_daemonset(t: Test, script: str) -> None:
    trial = Trial(t, script, lab_label="envapi-dshp-hog128-h200-c5-hp80")
    trial.set_up(CONDITIONS)
    result = trial.reboot()
    trial.measure(result)

    result.expect_all_pods_running()
    result.expect_no_stall()
    result.expect_clean_end_state()
