"""Does the node recover when kubelet restarts just after Flannel is ready, under lock contention?

The trial:
- Flannel and Multus reach the API server directly (not through the kubernetes Service)
- one backend Deployment is rolling-restarted every 5 s for the whole trial
- restart kubelet 3 s after Flannel is ready
- 64 xtables lock contention loops
- 80 hostPort pods

Expected: every pod on the node Running again, as in the lab's final-v14 run (99 s after the reboot).

Lab runs with this combination (label `envapi-chaossettlekubelet-h64-c5-hp80`):
- t282 (2026-11-13 14:54, earlier v14): all pods Running 110 s after the reboot; Flannel never ready
- t331 (2026-11-13 19:23, final v14): all pods Running 99 s after the reboot; Flannel never ready
"""

from flannel import REQUIRES, SCRIPT, Chaos, Conditions, Trial

from ktest import Test, scenario

CONDITIONS = Conditions(
    api_endpoint_direct=True,
    endpoint_churn_every=5,
    hostport_pods=80,
    lock_contention_loops=64,
    chaos=Chaos.RESTART_KUBELET_WHILE_SETTLING,
)


@scenario(requires=REQUIRES, params=SCRIPT)
def restart_kubelet_while_settling_lock_contention_80_hostports(t: Test, script: str) -> None:
    trial = Trial(t, script, lab_label="envapi-chaossettlekubelet-h64-c5-hp80")
    trial.set_up(CONDITIONS)
    result = trial.reboot()
    trial.measure(result)

    result.expect_all_pods_running()
    result.expect_no_stall()
    result.expect_clean_end_state()
