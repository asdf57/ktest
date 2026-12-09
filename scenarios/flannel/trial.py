"""Does the lab node recover from a reboot under the conditions of one Flannel case?

    uv run ktest run scenarios/flannel/trial.py --set case=kill_hold_script [--set script=v13]

The trial passes when each pod on the node runs again in the watch window, Flannel does not stop,
and the startup script leaves no files or processes. lib/flannel/cases.py has the cases.
"""

from flannel import CASES, Trial

from ktest import Test, param, scenario

PARAMS = {
    "case": param(str, choices=list(CASES), doc="the case (lib/flannel/cases.py)"),
    "script": param(str, "v14", doc="the startup script version: none or vN"),
}


@scenario(params=PARAMS)
def flannel_trial(t: Test, case: str, script: str) -> None:
    Trial(t, CASES[case], script).run()
