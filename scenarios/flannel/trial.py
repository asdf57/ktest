"""One Flannel lab trial: reboot the lab node under one case's conditions and check that it recovers.

    ./ktest run scenarios/flannel/trial.py --set case=kill_hold_script [--set script=v13]

The cases (what each one asks, its lab label and conditions) are in lib/flannel/cases.py. Every trial
does what the lab's trial.sh + ab-scale.sh did: set the conditions, wait for a settled node, reboot it,
watch it recover, measure the boot. It passes when every pod on the node is Running again before the
watch ends, Flannel did not stall, and the startup script left nothing behind.
"""

from flannel import CASES, Trial

from ktest import Test, param, scenario


@scenario(
    requires=["node.exec", "node.reboot", "ansible.play", "cluster.apply"],
    params={
        "case": param(str, choices=list(CASES), doc="which trial (lib/flannel/cases.py)"),
        "script": param(str, "v14", doc="startup script version: none or vN"),
    },
)
def flannel_trial(t: Test, case: str, script: str) -> None:
    trial = Trial(t, CASES[case], script)
    t.log(CASES[case].question)
    trial.set_up()
    result = trial.reboot()
    trial.measure(result)

    result.expect_all_pods_running()
    result.expect_no_stall()
    result.expect_clean_end_state()
