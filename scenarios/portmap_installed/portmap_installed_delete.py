"""Do the pods stop without a portmap pile-up on the installed portmap v0.8.7? Expected: yes.

This is portmap_v087_delete.py without the install: the test uses the portmap that is installed on
the first node of the workers group. It stops if that portmap is not v0.8.7. Then it adds the load
and stops all pods at the same time. For details, see scenarios/lib/portmap.py.
"""

from portmap import V087, delete_test

from ktest import Test, scenario


@scenario()
def portmap_installed_delete(t: Test) -> None:
    delete_test(t, V087, install=False)
