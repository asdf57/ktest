import unittest

from ktest.engine.results import compute_status


class StatusTest(unittest.TestCase):

    def test_worst_outcome_wins(self) -> None:
        passed, failed = {"verdict": "pass"}, {"verdict": "fail"}
        self.assertEqual(compute_status([passed], [], 0), "passed")
        self.assertEqual(compute_status([passed, failed], [], 0), "failed")
        self.assertEqual(compute_status([failed], ["boom"], 0), "error")
        self.assertEqual(compute_status([failed], ["boom"], 1), "cleanup-incomplete")


if __name__ == "__main__":
    unittest.main()
