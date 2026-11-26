"""`ktest health`: check the site's health recipes and fix what is broken, without running a test."""

from ktest import Test, scenario
from ktest.health import recipes


@scenario
def health(t: Test) -> None:
    # The runner already checked (and fixed) before calling this; report the result as checks.
    t.log(f"{len(recipes())} health recipes")
