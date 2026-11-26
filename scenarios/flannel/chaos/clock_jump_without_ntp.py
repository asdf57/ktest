"""Does the startup hold survive wall clock jumps when NTP cannot correct them?

The trial:
- Flannel and Multus reach the API server directly (not through the kubernetes Service)
- one backend Deployment is rolling-restarted every 5 s for the whole trial
- jump the wall clock +45/-90 min with NTP stopped
- Flannel kept off the node until 240 s after the new boot
- 8 hostPort pods

Expected: every pod on the node Running again, as in the lab's final-v14 run (304 s after the reboot).

Lab runs with this combination (label `envapi-late240-chaosclockhold-c5-hp8`):
- t342 (2026-11-13 22:05, final v14): all pods Running 304 s after the reboot; Flannel 252 s after kubelet
"""

from flannel import REQUIRES, SCRIPT, Chaos, Conditions, Trial

from ktest import Test, scenario

CONDITIONS = Conditions(
    api_endpoint_direct=True,
    endpoint_churn_every=5,
    hostport_pods=8,
    flannel_delay=240,
    chaos=Chaos.CLOCK_JUMP_WITHOUT_NTP,
)


@scenario(requires=REQUIRES, params=SCRIPT)
def clock_jump_without_ntp(t: Test, script: str) -> None:
    trial = Trial(t, script, lab_label="envapi-late240-chaosclockhold-c5-hp8")
    trial.set_up(CONDITIONS)
    result = trial.reboot()
    trial.measure(result)

    result.expect_all_pods_running()
    result.expect_no_stall()
    result.expect_clean_end_state()
