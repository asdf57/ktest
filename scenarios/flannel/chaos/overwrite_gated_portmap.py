"""Can anything overwrite the gated portmap plugin while the hold is active?

The trial:
- Flannel and Multus reach the API server directly (not through the kubernetes Service)
- one backend Deployment is rolling-restarted every 5 s for the whole trial
- try to overwrite the gated portmap plugin
- Flannel kept off the node until 240 s after the new boot
- 8 hostPort pods

Expected: every pod on the node Running again, as in the lab's final-v14 run (286 s after the reboot).

Lab runs with this combination (label `envapi-late240-chaospmwrite-c5-hp8`):
- t341 (2026-11-13 21:55, final v14): all pods Running 286 s after the reboot; Flannel 254 s after kubelet
"""

from flannel import REQUIRES, SCRIPT, Chaos, Conditions, Trial

from ktest import Test, scenario

CONDITIONS = Conditions(
    api_endpoint_direct=True,
    endpoint_churn_every=5,
    hostport_pods=8,
    flannel_delay=240,
    chaos=Chaos.OVERWRITE_GATED_PORTMAP,
)


@scenario(requires=REQUIRES, params=SCRIPT)
def overwrite_gated_portmap(t: Test, script: str) -> None:
    trial = Trial(t, script, lab_label="envapi-late240-chaospmwrite-c5-hp8")
    trial.set_up(CONDITIONS)
    result = trial.reboot()
    trial.measure(result)

    result.expect_all_pods_running()
    result.expect_no_stall()
    result.expect_clean_end_state()
