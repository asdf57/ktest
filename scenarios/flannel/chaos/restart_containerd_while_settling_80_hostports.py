"""Does the node recover when containerd restarts just after Flannel is ready?

The trial:
- Flannel and Multus reach the API server directly (not through the kubernetes Service)
- one backend Deployment is rolling-restarted every 5 s for the whole trial
- restart containerd 3 s after Flannel is ready
- 80 hostPort pods

Expected: every pod on the node Running again, as in the lab's final-v14 run (221 s after the reboot).

Lab runs with this combination (label `envapi-chaossettlecontainerd-c5-hp80`):
- t283 (2026-11-13 15:02, earlier v14): all pods Running 209 s after the reboot; Flannel 14 s after kubelet
- t330 (2026-11-13 19:15, final v14): all pods Running 221 s after the reboot; Flannel 137 s after kubelet
"""

from flannel import REQUIRES, SCRIPT, Chaos, Conditions, Trial

from ktest import Test, scenario

CONDITIONS = Conditions(
    api_endpoint_direct=True,
    endpoint_churn_every=5,
    hostport_pods=80,
    chaos=Chaos.RESTART_CONTAINERD_WHILE_SETTLING,
)


@scenario(requires=REQUIRES, params=SCRIPT)
def restart_containerd_while_settling_80_hostports(t: Test, script: str) -> None:
    trial = Trial(t, script, lab_label="envapi-chaossettlecontainerd-c5-hp80")
    trial.set_up(CONDITIONS)
    result = trial.reboot()
    trial.measure(result)

    result.expect_all_pods_running()
    result.expect_no_stall()
    result.expect_clean_end_state()
