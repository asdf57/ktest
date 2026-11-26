"""Does the node recover when every disruption except the chaos happens in one boot?

The trial:
- Flannel and Multus reach the API server directly (not through the kubernetes Service)
- one backend Deployment is rolling-restarted every 5 s for the whole trial
- Flannel kept off the node until 240 s after the new boot
- kube-proxy's pod deleted 3 s after it starts
- four work pods deleted 45 s into the boot
- 128 CPU hogs for 10 min
- 200 xtables lock contention loops
- a hostPort DaemonSet pod on the node
- 80 hostPort pods

Expected: every pod on the node Running again, as in the lab's final-v14 run (305 s after the reboot).

Lab runs with this combination (label `envapi-hog128-h200-dshp-late240-earlydel-kpdel-c5-hp80`):
- t250 (2026-11-13 08:19, earlier v14): all pods Running 291 s after the reboot; Flannel 253 s after kubelet
- t322 (2026-11-13 18:36, final v14): all pods Running 305 s after the reboot; Flannel 254 s after kubelet
"""

from flannel import REQUIRES, SCRIPT, Conditions, Trial

from ktest import Test, scenario

CONDITIONS = Conditions(
    api_endpoint_direct=True,
    endpoint_churn_every=5,
    hostport_pods=80,
    lock_contention_loops=200,
    cpu_hog_loops=128,
    hostport_daemonset=True,
    flannel_delay=240,
    delete_kube_proxy_while_held=True,
    delete_pods_before_flannel=True,
)


@scenario(requires=REQUIRES, params=SCRIPT)
def everything_at_once(t: Test, script: str) -> None:
    trial = Trial(t, script, lab_label="envapi-hog128-h200-dshp-late240-earlydel-kpdel-c5-hp80")
    trial.set_up(CONDITIONS)
    result = trial.reboot()
    trial.measure(result)

    result.expect_all_pods_running()
    result.expect_no_stall()
    result.expect_clean_end_state()
