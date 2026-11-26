"""Does the node recover from the hold service stop/start/kill loop with every other disruption at once?

The trial:
- Flannel and Multus reach the API server directly (not through the kubernetes Service)
- one backend Deployment is rolling-restarted every 5 s for the whole trial
- stop/start/kill the hold service 8 times from 55 s
- Flannel kept off the node until 240 s after the new boot
- kube-proxy's pod deleted 3 s after it starts
- four work pods deleted 45 s into the boot
- 128 CPU hogs for 10 min
- 200 xtables lock contention loops
- a hostPort DaemonSet pod on the node
- 8 hostPort pods

Expected: v14 does NOT recover here. In the lab's final-v14 run, 82 pods were still ContainerCreating (6 Running) when the watch ended 797 s after the reboot, so this test fails on v14; that is the known result. A pass would mean the script now handles it.

Lab runs with this combination (label `envapi-hog128-h200-dshp-late240-earlydel-kpdel-chaosstopstart-c5-hp8`):
- t231 (2026-11-13 06:27, earlier v14): NOT all pods Running after 799 s (83 ContainerCreating 6 Running); Flannel never ready
- t251 (2026-11-13 08:02, earlier v14): NOT all pods Running after 801 s (82 ContainerCreating 6 Running); Flannel never ready
- t262 (2026-11-13 13:30, earlier v14): NOT all pods Running after 1115 s (9 ContainerCreating 81 Running); Flannel 989 s after kubelet
- t310 (2026-11-13 17:15, final v14): NOT all pods Running after 797 s (82 ContainerCreating 6 Running); Flannel never ready
"""

from flannel import REQUIRES, SCRIPT, Chaos, Conditions, Trial

from ktest import Test, scenario

CONDITIONS = Conditions(
    api_endpoint_direct=True,
    endpoint_churn_every=5,
    hostport_pods=8,
    lock_contention_loops=200,
    cpu_hog_loops=128,
    hostport_daemonset=True,
    flannel_delay=240,
    delete_kube_proxy_while_held=True,
    delete_pods_before_flannel=True,
    chaos=Chaos.STOP_START_HOLD_SERVICE_LOOP,
)


@scenario(requires=REQUIRES, params=SCRIPT)
def stop_start_hold_service_loop_under_everything(t: Test, script: str) -> None:
    trial = Trial(t, script, lab_label="envapi-hog128-h200-dshp-late240-earlydel-kpdel-chaosstopstart-c5-hp8")
    trial.set_up(CONDITIONS)
    result = trial.reboot()
    trial.measure(result)

    result.expect_all_pods_running()
    result.expect_no_stall()
    result.expect_clean_end_state()
