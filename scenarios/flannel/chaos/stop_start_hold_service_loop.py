"""Does the node recover when the hold service is stopped, started and killed over and over?

The trial:
- Flannel and Multus reach the API server directly (not through the kubernetes Service)
- one backend Deployment is rolling-restarted every 5 s for the whole trial
- stop/start/kill the hold service 8 times from 55 s
- Flannel kept off the node until 240 s after the new boot
- 8 hostPort pods

Expected: every pod on the node Running again, as in the lab's final-v14 run (319 s after the reboot).

Lab runs with this combination (label `envapi-late240-chaosstopstart-c5-hp8`):
- t222 (2026-11-13 04:57, earlier v14): all pods Running 321 s after the reboot; Flannel 258 s after kubelet
- t242 (2026-11-13 07:04, earlier v14): all pods Running 320 s after the reboot; Flannel 255 s after kubelet
- t301 (2026-11-13 16:33, final v14): all pods Running 319 s after the reboot; Flannel 256 s after kubelet
"""

from flannel import REQUIRES, SCRIPT, Chaos, Conditions, Trial

from ktest import Test, scenario

CONDITIONS = Conditions(
    api_endpoint_direct=True,
    endpoint_churn_every=5,
    hostport_pods=8,
    flannel_delay=240,
    chaos=Chaos.STOP_START_HOLD_SERVICE_LOOP,
)


@scenario(requires=REQUIRES, params=SCRIPT)
def stop_start_hold_service_loop(t: Test, script: str) -> None:
    trial = Trial(t, script, lab_label="envapi-late240-chaosstopstart-c5-hp8")
    trial.set_up(CONDITIONS)
    result = trial.reboot()
    trial.measure(result)

    result.expect_all_pods_running()
    result.expect_no_stall()
    result.expect_clean_end_state()
