"""The explanation of a failed check: the expression of ok and the values of its names."""

import sys
import unittest
from dataclasses import dataclass

from ktest._explain import MAX_VALUE, explain

WANTED = "v2"


@dataclass
class Res:
    rc: int


def check(_name: str, ok: object = None) -> tuple[str, dict[str, str]] | None:
    """Explain the call in the caller, as t.check does."""
    del ok
    return explain(sys._getframe(1))  # noqa: SLF001  # the frame of the caller


class ExplainTest(unittest.TestCase):
    def test_a_comparison_shows_both_sides(self) -> None:
        version = "v1"
        self.assertEqual(check("x", version == WANTED), ("version == WANTED", {"version": "'v1'", "WANTED": "'v2'"}))

    def test_attributes_and_subscripts_show_their_value(self) -> None:
        res, counts = Res(1), {"ready": 2}
        found = check("x", res.rc == 0 and counts["ready"] > 3)
        self.assertEqual(found, ("res.rc == 0 and counts['ready'] > 3", {"res.rc": "1", "counts['ready']": "2"}))

    def test_a_call_runs_once_and_shows_its_arguments(self) -> None:
        calls: list[int] = []
        pods = ["a"]
        found = check("x", count(pods, calls) == 2)
        self.assertEqual(found, ("count(pods, calls) == 2", {"pods": "['a']", "calls": "[1]"}))
        self.assertEqual(calls, [1])

    def test_a_call_over_several_lines_and_ok_as_a_keyword(self) -> None:
        a = 1
        found = check(
            "x",
            ok=a in [2, 3],
        )
        self.assertEqual(found, ("a in [2, 3]", {"a": "1"}))

    def test_a_long_value_is_cut(self) -> None:
        text = "x" * 1000
        found = check("x", text == "")
        assert found is not None
        self.assertEqual(len(found[1]["text"]), MAX_VALUE)
        self.assertTrue(found[1]["text"].endswith("..."))

    def test_a_comprehension_shows_only_its_iterable(self) -> None:
        pods = [1, 2]
        found = check("x", all(p > 5 for p in pods))
        self.assertEqual(found, ("all((p > 5 for p in pods))", {"pods": "[1, 2]"}))

    def test_no_source_gives_none(self) -> None:
        scope = {"check": check}
        exec("found = check('x', 1 == 2)", scope)  # noqa: S102  # a fixed string of the test
        self.assertIsNone(scope["found"])


def count(items: list[str], calls: list[int]) -> int:
    """Count the items, and record the call in `calls`."""
    calls.append(1)
    return len(items)


if __name__ == "__main__":
    unittest.main()
