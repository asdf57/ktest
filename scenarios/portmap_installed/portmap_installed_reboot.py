"""Do the pods start again without a portmap pile-up after a reboot on the installed portmap v0.8.7?

Expected: yes. This is portmap_v087_reboot.py without the install: the test uses the portmap that is
installed on the first node of the workers group. It stops if that portmap is not v0.8.7. Then it
adds the load and reboots the node. For details, see scenarios/lib/portmap.py.
"""

from portmap import REBOOT_PARAMS, V087, reboot_test

from ktest import Test, scenario


@scenario(params=REBOOT_PARAMS)
def portmap_installed_reboot(t: Test, reboot_command: str, cni_hold_label: str) -> None:
    reboot_test(t, V087, reboot_command, cni_hold_label, install=False)
