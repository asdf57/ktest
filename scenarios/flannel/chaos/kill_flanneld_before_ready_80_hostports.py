"""Does the node recover when flanneld is killed repeatedly before it becomes ready?

The trial:
- Flannel and Multus reach the API server directly (not through the kubernetes Service)
- one backend Deployment is rolling-restarted every 5 s for the whole trial
- SIGKILL flanneld up to 3 times before it is ready
- 80 hostPort pods

Expected: every pod on the node Running again, as in the lab's final-v14 run (115 s after the reboot).

Lab runs with this combination (label `envapi-chaosflannelkill-c5-hp80`):
- t286 (2026-11-13 15:24, final v14): all pods Running 115 s after the reboot; Flannel 27 s after kubelet
"""

from flannel import REQUIRES, SCRIPT, Chaos, Conditions, Trial

from ktest import Test, scenario

CONDITIONS = Conditions(
    api_endpoint_direct=True,
    endpoint_churn_every=5,
    hostport_pods=80,
    chaos=Chaos.KILL_FLANNELD_BEFORE_READY,
)


@scenario(requires=REQUIRES, params=SCRIPT)
def kill_flanneld_before_ready_80_hostports(t: Test, script: str) -> None:
    trial = Trial(t, script, lab_label="envapi-chaosflannelkill-c5-hp80")
    trial.set_up(CONDITIONS)
    result = trial.reboot()
    trial.measure(result)

    result.expect_all_pods_running()
    result.expect_no_stall()
    result.expect_clean_end_state()
