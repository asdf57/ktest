"""Health recipes: problems that make a system unusable for the next test, and
how to fix them. Undo reverts what a run changed; recovery brings the system
back to a usable state when something went wrong (a node did not come back, a
platform claim is stuck, a label is missing).

    from ktest.health import recipe

    def restore_label(t: Test, problem: str) -> None:
        t.k8s.patch("v1", "Node", "beelink", {"metadata": {"labels": {"lab/flannel": "yes"}}}, undo=False)

    @recipe("lab/flannel label on beelink", fix=restore_label)
    def flannel_label(t: Test) -> str | None:
        node = t.k8s.get("v1", "Node", "beelink") or Json()
        if node.str("metadata", "labels", "lab/flannel", default="") != "yes":
            return "label missing"
        return None

A recipe's check is read-only and returns a problem description, or None when
healthy. Its fix runs at most once per occurrence; the check then runs again
and only a clean check counts as fixed. Recipes come from the files listed in
the site's `health:` and from any module that registers them. The runner checks
before every scenario (a problem that cannot be fixed means the scenario does
not run) and after a failed one; `ktest health` checks and fixes on its own.
Findings land in verdicts.json; a sweep stops while one is not fixed.
"""

import traceback
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import TypeAlias

from ._api import Test
from ._engine import call, engine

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
    after: str = ""  # what the check still reported after the fix
    error: str = ""


_recipes: list[Recipe] = []


def register(r: Recipe) -> Recipe:
    if not any(existing.name == r.name for existing in _recipes):
        _recipes.append(r)
    return r


def recipe(name: str, fix: Fix | None = None) -> Callable[[Check], Check]:
    """Register the decorated check as a health recipe with an optional fix."""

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
    """Run every recipe's check; fix what is broken; report to the engine.
    Returns the findings (empty when healthy)."""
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
                # chain=False: after a failed test this runs while its exception is handled; leave that out.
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
        call(engine().health_report, phase=phase, findings=[asdict(f) for f in findings])
    return findings
