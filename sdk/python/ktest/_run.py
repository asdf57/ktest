"""The link from Test to the run. A ktest run attaches itself. The test calls (check, metric,
artifact) call the run."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .engine.core import Run


class Cancelled(BaseException):
    """A signal stopped the test. ktest raises it in the test code. `except Exception` does not catch it."""


class _Current:  # pylint: disable=too-few-public-methods
    run: "Run | None" = None


def attach(r: "Run | None") -> None:
    """Make `r` the run of the calls in this process. None removes the run."""
    _Current.run = r


def run() -> "Run":
    """The run of this process."""
    if _Current.run is None:
        raise RuntimeError("no run: run the test with `ktest run`")
    return _Current.run
