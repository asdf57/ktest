"""One Flannel boot trial: reboot the lab node under one case's conditions and check that it recovers.

    uv run ktest run scenarios/flannel/trial.py --set case=kill_hold_script [--set script=v13]

It passes when every pod on the node is Running again within the watch window, Flannel did not stall,
and the startup script left nothing behind. The cases are in lib/flannel/cases.py.
"""

from flannel import CASES, Trial

from ktest import Test, param, scenario


@scenario(
    params={
        "case": param(str, choices=list(CASES), doc="which trial (lib/flannel/cases.py)"),
        "script": param(str, "v14", doc="startup script version: none or vN"),
    })
def flannel_trial(t: Test, case: str, script: str) -> None:
    Trial(t, CASES[case], script).run()
