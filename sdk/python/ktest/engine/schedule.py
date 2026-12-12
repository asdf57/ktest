"""The schedule of a sweep: which scenarios run alone, and which run together.

Tests do not depend on each other, so the order has no meaning. The schedule only decides what can
run at the same time. A scenario with parallel=True can run beside other parallel scenarios. Each
other scenario runs alone. In a round, the parallel scenarios are one group, at the place of the
first of them; the group runs with at most `jobs` runs at the same time."""

import os
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .._scenario import Scenario


@dataclass(frozen=True)
class Item:
    """A scenario of the sweep, with its resolved params."""
    path: str
    scenario: Scenario
    params: dict[str, Any]


def groups(items: Sequence[Item], jobs: int) -> list[list[int]]:
    """The groups of one round, in order, as indexes into items. With jobs=1, each scenario is a
    group of its own, in the order of the items."""
    if jobs <= 1:
        return [[i] for i in range(len(items))]
    found: list[list[int]] = []
    together: list[int] = []
    for i, item in enumerate(items):
        if not item.scenario.parallel:
            found.append([i])
            continue
        if not together:
            found.append(together)
        together.append(i)
    return found


def plan_text(items: Sequence[Item], jobs: int, repeat: int) -> str:
    """The schedule as text, for `ktest plan`."""
    planned = groups(items, jobs)
    together = sum(1 for g in planned if len(g) > 1)
    lines = [
        f"{len(items)} scenarios in {len(planned)} steps; at most {max(jobs, 1)} runs at the same time" +
        (f"; {repeat} rounds of these steps" if repeat > 1 else "")
    ]
    for step, group in enumerate(planned, 1):
        word = "together" if len(group) > 1 else "alone"
        for k, i in enumerate(group):
            prefix = f"{step:>3}  {word:<8}  " if k == 0 else " " * 15
            lines.append(prefix + os.path.relpath(items[i].path))
    if together:
        lines.append("The health recipes check and fix the system before and after each step with runs together.")
    return "\n".join(lines) + "\n"
