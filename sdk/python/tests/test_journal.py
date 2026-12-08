import tempfile
import unittest
from typing import Any, override

from ktest.engine._go import Struct, background
from ktest.engine.journal import Journal, exec_
from ktest.engine.results import compute_status


class JournalTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.path = self.enterContext(tempfile.TemporaryDirectory()) + "/undo.jsonl"
        self.ran: list[str] = []
        self.broken: set[str] = set()

    def undo(self, ctx: object, action: Any) -> None:
        cmd = action["exec"]["cmd"]
        self.ran.append(cmd)
        if cmd in self.broken:
            raise OSError("node down")

    def run_all(self) -> int:
        return Journal(self.path).run_all(background(), self.undo, lambda line: None)

    def journal(self, *cmds: str) -> Journal:
        j = Journal(self.path)
        for cmd in cmds:
            j.push(cmd, exec_("n", cmd, True))
        return j

    def test_undo_runs_newest_first(self) -> None:
        self.journal("a", "b", "c")
        self.assertEqual(self.run_all(), 0)
        self.assertEqual(self.ran, ["c", "b", "a"])

    def test_released_entries_are_not_undone(self) -> None:
        self.journal("a", "b").release(2)
        self.run_all()
        self.assertEqual(self.ran, ["a"])

    def test_a_failed_undo_stays_for_recover_and_the_rest_still_run(self) -> None:
        self.journal("a", "b", "c")
        self.broken = {"b"}
        self.assertEqual(self.run_all(), 1)
        self.assertEqual(self.ran, ["c", "b", "a"])
        self.broken, self.ran = set(), []
        self.assertEqual(self.run_all(), 0)  # `ktest recover`: a new process reads the same file
        self.assertEqual(self.ran, ["b"])
        self.assertEqual(Journal(self.path).pending(), [])

    def test_ids_continue_after_a_reopen(self) -> None:
        self.journal("a", "b")
        self.assertEqual(Journal(self.path).push("c", exec_("n", "c", True)), 3)


class StatusTest(unittest.TestCase):
    def test_worst_outcome_wins(self) -> None:
        passed, failed = Struct(verdict="pass"), Struct(verdict="fail")
        self.assertEqual(compute_status([passed], [], 0), "passed")
        self.assertEqual(compute_status([passed, failed], [], 0), "failed")
        self.assertEqual(compute_status([failed], ["boom"], 0), "error")
        self.assertEqual(compute_status([failed], ["boom"], 1), "cleanup-incomplete")


if __name__ == "__main__":
    unittest.main()
