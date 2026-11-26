"""Does the node recover when the frozen kube-proxy container is removed while held?

The trial:
- Flannel and Multus reach the API server directly (not through the kubernetes Service)
- one backend Deployment is rolling-restarted every 5 s for the whole trial
- remove the held kube-proxy container 70 s into the boot
- Flannel kept off the node until 240 s after the new boot
- 80 hostPort pods

Expected: every pod on the node Running again, as in the lab's final-v14 run (293 s after the reboot).

Lab runs with this combination (label `envapi-late240-chaoskpkill-c5-hp80`):
- t284 (2026-11-13 15:12, final v14): all pods Running 293 s after the reboot; Flannel 257 s after kubelet
"""

from flannel import REQUIRES, SCRIPT, Chaos, Conditions, Trial

from ktest import Test, scenario

CONDITIONS = Conditions(
    api_endpoint_direct=True,
    endpoint_churn_every=5,
    hostport_pods=80,
    flannel_delay=240,
    chaos=Chaos.REMOVE_HELD_KUBE_PROXY_CONTAINER,
)


@scenario(requires=REQUIRES, params=SCRIPT)
def remove_held_kube_proxy_container_80_hostports(t: Test, script: str) -> None:
    trial = Trial(t, script, lab_label="envapi-late240-chaoskpkill-c5-hp80")
    trial.set_up(CONDITIONS)
    result = trial.reboot()
    trial.measure(result)

    result.expect_all_pods_running()
    result.expect_no_stall()
    result.expect_clean_end_state()
