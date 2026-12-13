"""The schedule of a sweep: which tests run alone, and which tests run together.

A test does not depend on another test. Thus the order has no meaning. The schedule only decides
which tests run at the same time. A test with parallel=True can run together with other parallel
tests. Each other test runs alone. In a round, the parallel tests are one group, at the place of the
first of them. The group runs with at most `jobs` runs at the same time."""

import os
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .._scenario import Scenario


@dataclass(frozen=True)
class Item:
    """A test of the sweep, with its resolved params."""
    path: str
    scenario: Scenario
    params: dict[str, Any]


def groups(items: Sequence[Item], jobs: int) -> list[list[int]]:
    """The groups of one round, in order, as indexes into items. With jobs=1, each test is a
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
    """The schedule as text, for `ktest plan`: one line for each step, in order. A test that runs
    alone is its name. The tests that run together are [a, b, c]. A name is the path relative to the
    directory of all the tests, without .py."""
    if not items:
        return ""
    base = os.path.commonpath([os.path.dirname(i.path) for i in items])

    def name(i: int) -> str:
        return os.path.relpath(items[i].path, base).removesuffix(".py")

    lines = [f"{repeat} rounds of:"] if repeat > 1 else []
    for group in groups(items, jobs):
        lines.append("[" + ", ".join(name(i) for i in group) + "]" if len(group) > 1 else name(group[0]))
    return "\n".join(lines) + "\n"
