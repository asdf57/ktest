"""The link from the SDK to the engine. The engine runs in the same process: an SDK call is a method
call on the current run (`ktest run`, or a KtestClient)."""

from collections.abc import Callable
from typing import TYPE_CHECKING, ParamSpec, TypeVar

if TYPE_CHECKING:
    from .engine.core import Run
    from .engine.platform import Platform

P = ParamSpec("P")
R = TypeVar("R")


class KtestError(Exception):
    """An engine call failed."""


class GuardRefused(KtestError):
    """A guard refused the call (another node is still disrupted, or a reboot is not confirmed)."""


class Cancelled(BaseException):
    """The run stops. Cancelled derives from BaseException, so `except Exception` in a scenario does
    not catch it."""


class _Current:  # pylint: disable=too-few-public-methods
    run: "Run | None" = None


def attach(run: "Run | None") -> None:
    """Make `run` the engine of the SDK calls in this process (None: no engine)."""
    _Current.run = run


def engine() -> "Run":
    """The engine of this process."""
    if _Current.run is None:
        raise RuntimeError("no engine: run scenarios with `ktest run`, or open a ktest.KtestClient")
    return _Current.run


def platform() -> "Platform":
    """The platform of the engine of this process: the nodes, the cluster and the undo journal."""
    run = engine()
    return run.platform


def call(fn: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
    """Call an engine method. If the run stops, raise Cancelled. Other engine errors become KtestError."""
    run = engine()
    if run.ctx.err() is not None:
        raise Cancelled("the run is being stopped")
    try:
        return fn(*args, **kwargs)
    except KtestError:
        raise
    except Exception as e:
        if run.ctx.err() is not None:
            raise Cancelled(f"the run is being stopped: {e}") from e
        raise KtestError(str(e)) from e
