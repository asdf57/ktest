import unittest

from ktest.engine.results import compute_status


class StatusTest(unittest.TestCase):

    def test_worst_outcome_wins(self) -> None:
        passed, failed = {"verdict": "pass"}, {"verdict": "fail"}
        self.assertEqual(compute_status([passed], [], True, True), "passed")
        self.assertEqual(compute_status([passed, failed], [], True, True), "failed")
        self.assertEqual(compute_status([passed], ["a background task failed"], True, True), "failed")
        self.assertEqual(compute_status([passed], ["boom"], True, False), "stopped")
        self.assertEqual(compute_status([], ["cannot load"], False, False), "error")


if __name__ == "__main__":
    unittest.main()
