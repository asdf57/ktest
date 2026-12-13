"""`ktest health`: run the health recipes of the site file and fix the problems. No test runs."""

from ktest import Test, scenario
from ktest.health import recipes


@scenario
def health(t: Test) -> None:
    # The runner ran the checks and the fixes before this function. The findings are in the results.
    t.log(f"{len(recipes())} health recipes")
