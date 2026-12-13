"""The link from Test to the run. A ktest run attaches itself and its engine. The platform objects
of Test (ktest_api) call the engine. The test calls (check, metric, artifact) call the run."""

from typing import TYPE_CHECKING

from ktest_api import _current

if TYPE_CHECKING:
    from .engine.core import Run


class _Current:  # pylint: disable=too-few-public-methods
    run: "Run | None" = None


def attach(r: "Run | None") -> None:
    """Make `r` the run of the calls in this process. Make its engine the engine of ktest_api.
    None removes the run."""
    _Current.run = r
    _current.attach(r.engine if r is not None else None)


def run() -> "Run":
    """The run of this process."""
    if _Current.run is None:
        raise RuntimeError("no run: run the test with `ktest run`")
    return _Current.run
