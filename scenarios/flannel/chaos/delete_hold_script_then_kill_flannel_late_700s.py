"""Does the node recover when the hold script is deleted and killed, and Flannel comes very late (700 s)?

The trial:
- Flannel and Multus reach the API server directly (not through the kubernetes Service)
- one backend Deployment is rolling-restarted every 5 s for the whole trial
- delete the hold script from disk and SIGKILL its service
- Flannel kept off the node until 700 s after the new boot
- 8 hostPort pods

Expected: every pod on the node Running again, as in the lab's final-v14 run (783 s after the reboot).

Lab runs with this combination (label `envapi-late700-chaosrmkill-c5-hp8`):
- t312 (2026-11-13 17:54, final v14): all pods Running 783 s after the reboot; Flannel 720 s after kubelet
"""

from flannel import REQUIRES, SCRIPT, Chaos, Conditions, Trial

from ktest import Test, scenario

CONDITIONS = Conditions(
    api_endpoint_direct=True,
    endpoint_churn_every=5,
    hostport_pods=8,
    flannel_delay=700,
    chaos=Chaos.DELETE_HOLD_SCRIPT_THEN_KILL,
)


@scenario(requires=REQUIRES, params=SCRIPT)
def delete_hold_script_then_kill_flannel_late_700s(t: Test, script: str) -> None:
    trial = Trial(t, script, lab_label="envapi-late700-chaosrmkill-c5-hp8")
    trial.set_up(CONDITIONS)
    result = trial.reboot()
    trial.measure(result)

    result.expect_all_pods_running()
    result.expect_no_stall()
    result.expect_clean_end_state()
