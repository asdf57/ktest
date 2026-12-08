"""Entry point the engine starts: `python3 -m ktest.runner describe|run <file>`."""

import importlib.util
import inspect
import json
import os
import sys
import traceback

from . import _scenario, health
from ._api import Test
from ._json import get_dict, get_int, get_list, get_str
from ._rpc import Cancelled, call, call_obj

# Exit code telling the engine the runner already reported the failure itself.
EXIT_REPORTED = 3


def load(path: str) -> _scenario.Scenario:
    """Import the scenario file and return its single @scenario."""
    path = os.path.abspath(path)
    sys.path.insert(0, os.path.dirname(path))
    # Shared scenario code lives in a lib/ directory next to the scenario or in an ancestor directory.
    d = os.path.dirname(path)
    while d != os.path.dirname(d):
        lib = os.path.join(d, "lib")
        if os.path.isdir(lib):
            sys.path.insert(0, lib)
            break
        d = os.path.dirname(d)
    spec = importlib.util.spec_from_file_location("ktest_scenario", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"{path}: cannot be imported")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if len(_scenario._registry) != 1:
        names = [s.name for s in _scenario._registry]
        raise SystemExit(f"{path}: expected exactly one @scenario, found {len(names)}: {names}")
    found = _scenario._registry[0]
    if not found.doc:
        found.doc = inspect.cleandoc(module.__doc__ or "")
    return found


def import_site_files(prefix: str, paths: list[str]) -> None:
    """Import the site's Python files (`actions:`, `health:`); importing registers what they define."""
    for i, path in enumerate(paths):
        sys.path.insert(0, os.path.dirname(path))
        spec = importlib.util.spec_from_file_location(f"{prefix}_{i}", path)
        if spec is None or spec.loader is None:
            raise SystemExit(f"{path}: cannot be imported")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] not in ("describe", "run"):
        raise SystemExit("usage: python3 -m ktest.runner describe|run <scenario.py>")
    command, path = argv
    scenario = load(path)
    if command == "describe":
        json.dump(scenario.describe(), sys.stdout)
        return 0
    info = call_obj("run.info")
    t = Test(info)
    import_site_files("ktest_actions", info.strs("actions"))
    import_site_files("ktest_health", info.strs("health"))
    try:
        before = health.ensure_healthy(t, "before")
        broken = [f for f in before if not f.fixed]
        if broken:
            call("run.error", message="the system is unhealthy before the test; not running it: "
                 + "; ".join(f"{f.recipe}: {f.after or f.problem}" for f in broken))
            return EXIT_REPORTED
        scenario.fn(t, **info.obj("params"))
    except Cancelled:
        return EXIT_REPORTED
    except BaseException:
        text = traceback.format_exc()
        sys.stderr.write(text)
        try:
            call("run.error", message=text.strip().splitlines()[-1] + "\n" + text)
        except BaseException:
            return 1
        _after_failure(t, scenario)
        return EXIT_REPORTED
    finally:
        t.stop_background()
        try:
            t.save_notes()
        except BaseException:
            pass
    status = call_obj("run.status")
    if status.int("failed_checks", default=0) or status.int("errors", default=0):
        _after_failure(t, scenario)
    return 0


def _after_failure(t: Test, scenario: _scenario.Scenario) -> None:
    """A failed or errored test may have left the system unusable: capture the state (collectors), let
    the test put right what only it knows, then run the site's health recipes."""
    try:
        call("collect.run")
        if scenario.recover is not None:
            scenario.recover(t)
        health.ensure_healthy(t, "after")
    except Cancelled:
        pass
    except BaseException:
        text = traceback.format_exc()
        sys.stderr.write(text)
        call("run.error", message="recovery after the failure failed: " + text.strip().splitlines()[-1] + "\n" + text)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
