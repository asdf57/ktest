"""How fast does the node recover under xtables lock contention that fades as pods come up?

The trial:
- Flannel and Multus reach the API server directly (not through the kubernetes Service)
- one backend Deployment is rolling-restarted every 5 s for the whole trial
- 64 decaying lock contention loops
- 2 hostPort pods

Expected: every pod on the node Running again, as in the lab's final-v14 run (98 s after the reboot).

Lab runs with this combination (label `envapi-g64-c5-hp2`):
- t272 (2026-11-13 14:11, earlier v14): all pods Running 115 s after the reboot; Flannel 26 s after kubelet
- t320 (2026-11-13 18:13, final v14): all pods Running 98 s after the reboot; Flannel 27 s after kubelet
"""

from flannel import REQUIRES, SCRIPT, Conditions, Trial

from ktest import Test, scenario

CONDITIONS = Conditions(
    api_endpoint_direct=True,
    endpoint_churn_every=5,
    hostport_pods=2,
    lock_contention_loops=64,
    lock_contention_decays=True,
)


@scenario(requires=REQUIRES, params=SCRIPT)
def decaying_lock_contention_2_hostports(t: Test, script: str) -> None:
    trial = Trial(t, script, lab_label="envapi-g64-c5-hp2")
    trial.set_up(CONDITIONS)
    result = trial.reboot()
    trial.measure(result)

    result.expect_all_pods_running()
    result.expect_no_stall()
    result.expect_clean_end_state()
