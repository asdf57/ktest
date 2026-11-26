"""Does the node recover when the hold script is deleted from disk and its service killed?

The trial:
- Flannel and Multus reach the API server directly (not through the kubernetes Service)
- one backend Deployment is rolling-restarted every 5 s for the whole trial
- delete the hold script from disk and SIGKILL its service
- Flannel kept off the node until 240 s after the new boot
- 8 hostPort pods

Expected: every pod on the node Running again (302 s after the reboot in the lab's final-v14 run), but the end
state is NOT clean: with the hold script gone, nothing releases what it held, so kube-proxy stays frozen, a hold
mount stays and portmap stays gated. The lab's final-v14 run ended the same way, so this test fails on v14 at the
end-state checks; that is the known result. A pass would mean the script now cleans up after its own deletion.

Lab runs with this combination (label `envapi-late240-chaosrmkill-c5-hp8`):
- t303 (2026-11-13 16:52, final v14): all pods Running 302 s after the reboot; Flannel 253 s after kubelet; end
  state kube-proxy=FROZEN hold-mounts=1 portmap=GATED
"""

from flannel import REQUIRES, SCRIPT, Chaos, Conditions, Trial

from ktest import Test, scenario

CONDITIONS = Conditions(
    api_endpoint_direct=True,
    endpoint_churn_every=5,
    hostport_pods=8,
    flannel_delay=240,
    chaos=Chaos.DELETE_HOLD_SCRIPT_THEN_KILL,
)


@scenario(requires=REQUIRES, params=SCRIPT)
def delete_hold_script_then_kill(t: Test, script: str) -> None:
    trial = Trial(t, script, lab_label="envapi-late240-chaosrmkill-c5-hp8")
    trial.set_up(CONDITIONS)
    result = trial.reboot()
    trial.measure(result)

    result.expect_all_pods_running()
    result.expect_no_stall()
    result.expect_clean_end_state()
