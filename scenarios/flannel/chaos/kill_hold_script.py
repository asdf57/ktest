"""Does the node recover when the hold script is SIGKILLed mid-boot?

The trial:
- Flannel and Multus reach the API server directly (not through the kubernetes Service)
- one backend Deployment is rolling-restarted every 5 s for the whole trial
- SIGKILL the hold script 70 s into the boot
- Flannel kept off the node until 240 s after the new boot
- 8 hostPort pods

Expected: every pod on the node Running again, as in the lab's final-v14 runs (284 and 296 s after the reboot).

Lab runs with this combination (label `envapi-late240-chaoskill9-c5-hp8`):
- t240 (2026-11-13 04:33, earlier v14): all pods Running 333 s after the reboot; Flannel 260 s after kubelet
- t245 (2026-11-13 07:24, earlier v14): all pods Running 323 s after the reboot; Flannel 259 s after kubelet
- t300 (2026-11-13 16:22, final v14): all pods Running 284 s after the reboot; Flannel 252 s after kubelet
- t323 (2026-11-13 18:48, final v14): all pods Running 296 s after the reboot; Flannel 253 s after kubelet
"""

from flannel import REQUIRES, SCRIPT, Chaos, Conditions, Trial

from ktest import Test, scenario

CONDITIONS = Conditions(
    api_endpoint_direct=True,
    endpoint_churn_every=5,
    hostport_pods=8,
    flannel_delay=240,
    chaos=Chaos.KILL_HOLD_SCRIPT,
)


@scenario(requires=REQUIRES, params=SCRIPT)
def kill_hold_script(t: Test, script: str) -> None:
    trial = Trial(t, script, lab_label="envapi-late240-chaoskill9-c5-hp8")
    trial.set_up(CONDITIONS)
    result = trial.reboot()
    trial.measure(result)

    result.expect_all_pods_running()
    result.expect_no_stall()
    result.expect_clean_end_state()
