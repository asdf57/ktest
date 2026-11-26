"""Does the startup hold survive the wall clock jumping forward and back?

The trial:
- Flannel and Multus reach the API server directly (not through the kubernetes Service)
- one backend Deployment is rolling-restarted every 5 s for the whole trial
- jump the wall clock +45/-90 min
- Flannel kept off the node until 240 s after the new boot
- 8 hostPort pods

Expected: every pod on the node Running again, as in the lab's final-v14 run (299 s after the reboot).

Lab runs with this combination (label `envapi-late240-chaosclockjump-c5-hp8`):
- t340 (2026-11-13 21:45, final v14): all pods Running 299 s after the reboot; Flannel 252 s after kubelet
"""

from flannel import REQUIRES, SCRIPT, Chaos, Conditions, Trial

from ktest import Test, scenario

CONDITIONS = Conditions(
    api_endpoint_direct=True,
    endpoint_churn_every=5,
    hostport_pods=8,
    flannel_delay=240,
    chaos=Chaos.CLOCK_JUMP,
)


@scenario(requires=REQUIRES, params=SCRIPT)
def clock_jump(t: Test, script: str) -> None:
    trial = Trial(t, script, lab_label="envapi-late240-chaosclockjump-c5-hp8")
    trial.set_up(CONDITIONS)
    result = trial.reboot()
    trial.measure(result)

    result.expect_all_pods_running()
    result.expect_no_stall()
    result.expect_clean_end_state()
