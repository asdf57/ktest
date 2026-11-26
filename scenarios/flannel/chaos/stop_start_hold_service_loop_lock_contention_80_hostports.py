"""Does the node recover from the hold service stop/start/kill loop under lock contention with 80 hostPort pods?

The trial:
- Flannel and Multus reach the API server directly (not through the kubernetes Service)
- one backend Deployment is rolling-restarted every 5 s for the whole trial
- stop/start/kill the hold service 8 times from 55 s
- Flannel kept off the node until 240 s after the new boot
- 64 xtables lock contention loops
- 80 hostPort pods

Expected: v14 does NOT recover here. In the lab's final-v14 run, 80 pods were still ContainerCreating (9 Running) when the watch ended 797 s after the reboot, so this test fails on v14; that is the known result. A pass would mean the script now handles it.

Lab runs with this combination (label `envapi-late240-h64-chaosstopstart-c5-hp80`):
- t311 (2026-11-13 17:34, final v14): NOT all pods Running after 797 s (80 ContainerCreating 9 Running); Flannel 474 s after kubelet
"""

from flannel import REQUIRES, SCRIPT, Chaos, Conditions, Trial

from ktest import Test, scenario

CONDITIONS = Conditions(
    api_endpoint_direct=True,
    endpoint_churn_every=5,
    hostport_pods=80,
    lock_contention_loops=64,
    flannel_delay=240,
    chaos=Chaos.STOP_START_HOLD_SERVICE_LOOP,
)


@scenario(requires=REQUIRES, params=SCRIPT)
def stop_start_hold_service_loop_lock_contention_80_hostports(t: Test, script: str) -> None:
    trial = Trial(t, script, lab_label="envapi-late240-h64-chaosstopstart-c5-hp80")
    trial.set_up(CONDITIONS)
    result = trial.reboot()
    trial.measure(result)

    result.expect_all_pods_running()
    result.expect_no_stall()
    result.expect_clean_end_state()
