"""Load a test file and run its @scenario function. The engine calls these functions in its own process."""

import importlib.util
import inspect
import os
import sys
import traceback

from ktest_api import Cancelled, Json
from ktest_api._current import call

from . import _scenario
from ._run import run as current
from ._test import Test


class LoadError(Exception):
    """ktest cannot load a test file."""


def load(path: str) -> _scenario.Scenario:
    """Import the test file and return its Scenario. The file must have exactly one @scenario."""
    path = os.path.abspath(path)
    _add_path(os.path.dirname(path))
    # Shared code is in a lib/ directory next to the test or in a parent directory.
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


def run(scenario: _scenario.Scenario) -> bool:
    """Run the test. Returns True if the test function reached its end, False if it raised an
    exception or was cancelled. Errors go to the run (run.error), not to the caller."""
    r = current()
    info = Json(call(r.engine, r.info))
    t = Test(info, r.engine)
    try:
        scenario.fn(t, **info.obj("params"))
    except Cancelled:
        return False
    except BaseException:  # pylint: disable=broad-exception-caught  # the run records each error
        _report(traceback.format_exc())
        return False
    finally:
        t.stop_background()
    return True


def _report(text: str, prefix: str = "") -> None:
    sys.stderr.write(text)
    try:
        r = current()
        call(r.engine, r.error, message=prefix + text.strip().splitlines()[-1] + "\n" + text)
    except Cancelled:
        pass


def _add_path(directory: str) -> None:
    if directory not in sys.path:
        sys.path.insert(0, directory)


def _import(path: str, name: str) -> object:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise LoadError(f"{path}: Python cannot import the file")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as e:
        raise LoadError(f"{path}: {type(e).__name__}: {e}") from e
    return module
