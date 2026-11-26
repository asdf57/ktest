"""Does the node recover when the hold service is restarted mid-boot?

The trial:
- Flannel and Multus reach the API server directly (not through the kubernetes Service)
- one backend Deployment is rolling-restarted every 5 s for the whole trial
- restart the hold service 70 s into the boot
- Flannel kept off the node until 240 s after the new boot
- 8 hostPort pods

Expected: every pod on the node Running again, as in the lab's final-v14 run (296 s after the reboot).

Lab runs with this combination (label `envapi-late240-chaosrestart-c5-hp8`):
- t224 (2026-11-13 05:18, earlier v14): all pods Running 319 s after the reboot; Flannel 259 s after kubelet
- t244 (2026-11-13 07:14, earlier v14): all pods Running 289 s after the reboot; Flannel 252 s after kubelet
- t302 (2026-11-13 16:42, final v14): all pods Running 296 s after the reboot; Flannel 251 s after kubelet
"""

from flannel import REQUIRES, SCRIPT, Chaos, Conditions, Trial

from ktest import Test, scenario

CONDITIONS = Conditions(
    api_endpoint_direct=True,
    endpoint_churn_every=5,
    hostport_pods=8,
    flannel_delay=240,
    chaos=Chaos.RESTART_HOLD_SERVICE,
)


@scenario(requires=REQUIRES, params=SCRIPT)
def restart_hold_service(t: Test, script: str) -> None:
    trial = Trial(t, script, lab_label="envapi-late240-chaosrestart-c5-hp8")
    trial.set_up(CONDITIONS)
    result = trial.reboot()
    trial.measure(result)

    result.expect_all_pods_running()
    result.expect_no_stall()
    result.expect_clean_end_state()
