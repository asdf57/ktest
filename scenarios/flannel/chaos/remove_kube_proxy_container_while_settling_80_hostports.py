"""Does the node recover when kube-proxy's container is removed just after Flannel is ready?

The trial:
- Flannel and Multus reach the API server directly (not through the kubernetes Service)
- one backend Deployment is rolling-restarted every 5 s for the whole trial
- remove the kube-proxy container 4 s after Flannel is ready
- 80 hostPort pods

Expected: every pod on the node Running again, as in the lab's final-v14 run (101 s after the reboot).

Lab runs with this combination (label `envapi-chaossettlekpkill-c5-hp80`):
- t285 (2026-11-13 15:18, final v14): all pods Running 101 s after the reboot; Flannel 24 s after kubelet
"""

from flannel import REQUIRES, SCRIPT, Chaos, Conditions, Trial

from ktest import Test, scenario

CONDITIONS = Conditions(
    api_endpoint_direct=True,
    endpoint_churn_every=5,
    hostport_pods=80,
    chaos=Chaos.REMOVE_KUBE_PROXY_CONTAINER_WHILE_SETTLING,
)


@scenario(requires=REQUIRES, params=SCRIPT)
def remove_kube_proxy_container_while_settling_80_hostports(t: Test, script: str) -> None:
    trial = Trial(t, script, lab_label="envapi-chaossettlekpkill-c5-hp80")
    trial.set_up(CONDITIONS)
    result = trial.reboot()
    trial.measure(result)

    result.expect_all_pods_running()
    result.expect_no_stall()
    result.expect_clean_end_state()
