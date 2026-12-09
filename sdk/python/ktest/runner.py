"""Load a scenario file and run its scenario. The engine calls these functions in its own process."""

import importlib.util
import inspect
import os
import sys
import traceback

from . import _scenario, health
from ._api import PreflightFailed, Test
from ._engine import Cancelled, call, engine
from ._json import Json


class LoadError(Exception):
    """A scenario file or a health recipe file cannot be loaded."""


def load(path: str) -> _scenario.Scenario:
    """Import the scenario file and return its scenario. The file must have exactly one @scenario."""
    path = os.path.abspath(path)
    _add_path(os.path.dirname(path))
    # Shared scenario code is in a lib/ directory next to the scenario or in a parent directory.
    d = os.path.dirname(path)
    while d != os.path.dirname(d):
        lib = os.path.join(d, "lib")
        if os.path.isdir(lib):
            _add_path(lib)
            break
        d = os.path.dirname(d)
    _scenario.registry.clear()
    module = _import(path, "ktest_scenario")
    if len(_scenario.registry) != 1:
        names = [s.name for s in _scenario.registry]
        raise LoadError(f"{path}: expected exactly one @scenario, found {len(names)}: {names}")
    found = _scenario.registry[0]
    if not found.doc:
        found.doc = inspect.cleandoc(module.__doc__ or "")
    return found


def run(scenario: _scenario.Scenario) -> None:
    """Run the health recipes, then the scenario. Errors go to the run (run.error), not to the caller."""
    info = Json(call(engine().info))
    t = Test(info)
    try:
        for i, path in enumerate(info.strs("health")):
            _add_path(os.path.dirname(path))
            _import(path, f"ktest_health_{i}")
        before = health.ensure_healthy(t, "before")
        broken = [f for f in before if not f.fixed]
        if broken:
            call(engine().error,
                 message="the system is unhealthy before the test; the test does not run: " +
                 "; ".join(f"{f.recipe}: {f.after or f.problem}" for f in broken))
            return
        scenario.fn(t, **info.obj("params"))
    except Cancelled:
        return
    except PreflightFailed as e:
        call(engine().error, message=str(e))
        return
    except BaseException:  # pylint: disable=broad-exception-caught  # the run records every error
        _report(traceback.format_exc())
        _after_failure(t)
        return
    finally:
        t.stop_background()
    failed_checks, errors = call(engine().run_status)
    if failed_checks or errors:
        _after_failure(t)


def _after_failure(t: Test) -> None:
    """A failed test can leave the system unusable. Save the state (collectors), then run the
    site's health recipes."""
    try:
        call(engine().collect_run)
        health.ensure_healthy(t, "after")
    except Cancelled:
        pass
    except BaseException:  # pylint: disable=broad-exception-caught
        _report(traceback.format_exc(), "recovery after the failure failed: ")


def _report(text: str, prefix: str = "") -> None:
    sys.stderr.write(text)
    try:
        call(engine().error, message=prefix + text.strip().splitlines()[-1] + "\n" + text)
    except Cancelled:
        pass


def _add_path(directory: str) -> None:
    if directory not in sys.path:
        sys.path.insert(0, directory)


def _import(path: str, name: str) -> object:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise LoadError(f"{path}: cannot be imported")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as e:
        raise LoadError(f"{path}: {type(e).__name__}: {e}") from e
    return module
