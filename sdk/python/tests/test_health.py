import unittest
from typing import Any, cast, override
from unittest import mock

from ktest import Test, health


class FakeTest:
    dry_run = False

    def log(self, message: object) -> None:
        pass


class EnsureHealthyTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.saved = health._recipes[:]
        health._recipes.clear()
        self.reports: list[dict[str, Any]] = []
        patcher = mock.patch.object(health, "call", lambda method, **kw: self.reports.append(kw))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: health._recipes.__setitem__(slice(None), self.saved))

    def test_fixed_only_when_the_check_is_clean_again(self) -> None:
        state = {"broken": True}

        def fix(t: Test, problem: str) -> None:
            state["broken"] = False

        health.register(health.Recipe("fixable", lambda t: "broken" if state["broken"] else None, fix))
        health.register(health.Recipe("stays", lambda t: "still broken", lambda t, p: None))
        health.register(health.Recipe("healthy", lambda t: None))
        findings = health.ensure_healthy(cast(Test, FakeTest()), "before")
        self.assertEqual([(f.recipe, f.fixed) for f in findings], [("fixable", True), ("stays", False)])
        self.assertEqual(findings[1].after, "still broken")
        self.assertEqual(self.reports[0]["phase"], "before")

    def test_fix_error_and_check_exception(self) -> None:
        def boom(t: Test, problem: str) -> None:
            raise RuntimeError("cannot")

        def bad_check(t: Test) -> str | None:
            raise ValueError("unreachable")

        health.register(health.Recipe("fix raises", lambda t: "x", boom))
        health.register(health.Recipe("check raises", bad_check))
        findings = health.ensure_healthy(cast(Test, FakeTest()), "after")
        self.assertFalse(findings[0].fixed)
        self.assertIn("cannot", findings[0].error)
        self.assertEqual(findings[1].problem, "check failed: unreachable")

    def test_dry_run_does_not_fix(self) -> None:
        fixed: list[str] = []
        health.register(health.Recipe("r", lambda t: "x", lambda t, p: fixed.append(p)))
        t = FakeTest()
        t.dry_run = True
        findings = health.ensure_healthy(cast(Test, t), "before")
        self.assertEqual(fixed, [])
        self.assertFalse(findings[0].fixed)

    def test_no_report_when_healthy(self) -> None:
        health.register(health.Recipe("r", lambda t: None))
        self.assertEqual(health.ensure_healthy(cast(Test, FakeTest()), "before"), [])
        self.assertEqual(self.reports, [])


if __name__ == "__main__":
    unittest.main()
