"""Health recipes: problems that make a system unusable for the next test, and
how to fix them. Undo reverts what a run changed; recovery brings the system
back to a usable state when something went wrong (a node did not come back, a
platform claim is stuck, a label is missing).

    from ktest.health import recipe

    def restore_label(t: Test, problem: str) -> None:
        t.k8s.patch("v1", "Node", "beelink", {"metadata": {"labels": {"lab/flannel": "yes"}}})

    @recipe("lab/flannel label on beelink", fix=restore_label)
    def flannel_label(t: Test) -> str | None:
        labels = (t.k8s.get("v1", "Node", "beelink") or {}).get("metadata", {}).get("labels", {})
        if labels.get("lab/flannel") != "yes":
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

from ._api import Test
from ._rpc import call

type Check = Callable[[Test], str | None]
type Fix = Callable[[Test, str], None]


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
    """Run every recipe's check; fix what is broken (not in --dry-run); report to the engine.
    Returns the findings (empty when healthy)."""
    findings: list[Finding] = []
    for r in _recipes:
        problem = _check(t, r)
        if not problem:
            continue
        t.log(f"health ({phase}): {r.name}: {problem}")
        f = Finding(r.name, problem)
        if r.fix is not None and not t.dry_run:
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
        call("health.report", phase=phase, findings=[asdict(f) for f in findings])
    return findings


def load(paths: list[str]) -> None:
    """Import recipe files (the site's `health:` list); importing registers their recipes."""
    import importlib.util
    import os
    import sys

    for i, path in enumerate(paths):
        sys.path.insert(0, os.path.dirname(path))
        spec = importlib.util.spec_from_file_location(f"ktest_health_{i}", path)
        if spec is None or spec.loader is None:
            raise SystemExit(f"{path}: cannot be imported")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
