"""Health recipes find the problems that make the system unusable for the next
test, and fix them. The undo removes the changes of a run. A health recipe
repairs other problems: a node that did not come back, a platform claim that
does not move, a missing label.

    from ktest.health import recipe

    def restore_label(t: Test, problem: str) -> None:
        t.k8s.label("v1", "Node", "beelink", {"lab/flannel": "yes"}, undo=False)

    @recipe("lab/flannel label on beelink", fix=restore_label)
    def flannel_label(t: Test) -> str | None:
        node = t.k8s.get("v1", "Node", "beelink") or Json()
        if node.str("metadata", "labels", "lab/flannel", default="") != "yes":
            return "label missing"
        return None

The check of a recipe changes nothing. It returns a description of the problem,
or None if the system is healthy. The fix runs one time for each problem. Then
the check runs again. The problem is fixed only if the check returns None.
Recipes come from the files under `health:` in the site file, and from each
module that registers them. The runner runs the recipes before each test and
after a failed test. If a problem stays before a test, the test does not run.
`ktest health` runs the recipes without a test. verdicts.json contains the
findings. A sweep stops while a problem is not fixed.
"""

import traceback
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import TypeAlias

from ktest_api._current import call

from ._run import run
from ._test import Test

Check: TypeAlias = Callable[[Test], str | None]
Fix: TypeAlias = Callable[[Test, str], None]


@dataclass(frozen=True)
class Recipe:
    name: str
    check: Check
    fix: Fix | None = None


@dataclass
class Finding:
    recipe: str
    problem: str
    fixed: bool = False
    after: str = ""  # the problem that the check reported after the fix
    error: str = ""


_recipes: list[Recipe] = []


def register(r: Recipe) -> Recipe:
    if not any(existing.name == r.name for existing in _recipes):
        _recipes.append(r)
    return r


def recipe(name: str, fix: Fix | None = None) -> Callable[[Check], Check]:
    """Register the decorated check as a health recipe, with an optional fix."""

    def wrap(check: Check) -> Check:
        register(Recipe(name, check, fix))
        return check

    return wrap


def recipes() -> list[Recipe]:
    return list(_recipes)


def _check(t: Test, r: Recipe) -> str | None:
    try:
        return r.check(t)
    except Exception as e:
        return f"check failed: {e}"


def ensure_healthy(t: Test, phase: str) -> list[Finding]:
    """Run the check of each recipe. Fix each problem. Report the findings to the engine.
    Returns the findings. The list is empty if the system is healthy."""
    findings: list[Finding] = []
    for r in _recipes:
        problem = _check(t, r)
        if not problem:
            continue
        t.log(f"health ({phase}): {r.name}: {problem}")
        f = Finding(r.name, problem)
        if r.fix is not None:
            try:
                r.fix(t, problem)
            except Exception as e:
                # chain=False: after a failed test, this code runs while Python handles the exception of the
                # test. Do not add that exception to the traceback.
                f.error = f"{e}\n" + "".join(traceback.format_exception(e, chain=False))
            after = _check(t, r)
            f.after = after or ""
            f.fixed = after is None and not f.error
            if f.error:
                t.log(f"health ({phase}): {r.name}: the fix failed: {f.error.splitlines()[0]}")
            if f.fixed:
                t.log(f"health ({phase}): {r.name}: fixed")
            elif f.after:
                t.log(f"health ({phase}): {r.name}: NOT fixed: {f.after}")
        findings.append(f)
    if findings:
        call(run().health_report, phase=phase, findings=[asdict(f) for f in findings])
    return findings
