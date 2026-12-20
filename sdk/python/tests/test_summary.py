import json
import unittest

from ktest import (
    CniExecSummary,
    KubeProxySummary,
    LockHold,
    LockSummary,
    Peak,
    PressureSummary,
    ProcsSummary,
    ProgramStats,
    Summaries,
    Window,
)
from ktest.observe.summary import summarize


def lines(*records: dict[str, object]) -> bytes:
    return "\n".join(json.dumps(r) for r in records).encode()


class ExecSummaries(unittest.TestCase):
    def test_parents_and_peaks_by_program(self) -> None:
        data = lines(
            {"method": "proc_connector"},
            {"program": "portmap", "parent": "multus", "start": 0.0, "end": 5.0, "duration": 5.0},
            {"program": "portmap", "parent": "multus", "start": 1.0, "end": 6.0, "duration": 5.0},
            {"program": "iptables", "parent": "portmap", "start": 2.0, "end": 3.0, "duration": 1.0},
            {"program": "iptables", "parent": "kube-proxy", "start": 7.0, "end": 8.0, "duration": 1.0},
        )
        out = summarize("cni_exec", data)
        self.assertEqual(out["by_parent"], {"portmap<-multus": 2, "iptables<-portmap": 1, "iptables<-kube-proxy": 1})
        self.assertEqual(out["max_concurrent_by_program"], {"portmap": 2, "iptables": 1})
        self.assertEqual(out["max_concurrent"], 3)

    def test_typed_fields(self) -> None:
        data = lines(
            {"t": 1.0, "method": "proc_connector"},
            {"t": 2.0, "program": "portmap", "parent": "multus", "cni_command": "ADD", "args": "x", "duration": 2.0},
            {
                "t": 3.0,
                "program": "portmap",
                "parent": "multus",
                "cni_command": "DEL",
                "start": 4.0,
                "end": 8.0,
                "duration": 4.0,
            },
        )
        raw = summarize("cni_exec", data)
        out = CniExecSummary.from_raw(raw)
        self.assertEqual(out.records, 3)
        self.assertEqual(out.window, Window(1.0, 3.0))
        self.assertEqual(out.method, "proc_connector")
        self.assertEqual(out.processes, 2)
        self.assertEqual(out.by_program, {"portmap": ProgramStats(2, 6.0, 2.0, 4.0, 4.0)})
        self.assertEqual(out.by_cni_command["portmap DEL"].max, 4.0)
        self.assertEqual(out.by_parent, {"portmap<-multus": 2})
        self.assertEqual([p.cni_command for p in out.longest], ["DEL", "ADD"])
        self.assertEqual((out.longest[0].start, out.longest[0].end, out.longest[0].parent), (4.0, 8.0, "multus"))
        self.assertIs(out.raw, raw)


class ProcsSummaries(unittest.TestCase):
    def test_maxima_last_and_peaks(self) -> None:
        data = lines(
            {"t": 100.0, "count": {"portmap": 2}, "orphaned": {}, "oldest": {"portmap": 1.0}, "by_parent": {}},
            {
                "t": 103.0,
                "count": {"portmap": 5, "iptables": 5},
                "orphaned": {"portmap": 1},
                "oldest": {"portmap": 4.0},
                "by_parent": {"iptables<-portmap": 5},
            },
            {"t": 107.0, "count": {"portmap": 1}, "orphaned": {}, "oldest": {"portmap": 8.0}, "by_parent": {}},
        )
        out = summarize("procs", data)
        self.assertEqual(out["max_count"], {"portmap": 5, "iptables": 5})
        self.assertEqual(out["max_orphaned"], {"portmap": 1})
        self.assertEqual(out["oldest"], {"portmap": 8.0})
        self.assertEqual(out["max_by_parent"], {"iptables<-portmap": 5})
        self.assertEqual(out["last"], {"portmap": 1})
        self.assertEqual(
            out["peaks"], [{"t": 0.0, "count": {"portmap": 5, "iptables": 5}}, {"t": 5.0, "count": {"portmap": 1}}]
        )
        typed = ProcsSummary.from_raw(out)
        self.assertEqual(typed.records, 3)
        self.assertEqual(typed.window, Window(100.0, 107.0))
        self.assertEqual(typed.max_count, {"portmap": 5, "iptables": 5})
        self.assertEqual(typed.max_orphaned, {"portmap": 1})
        self.assertEqual(typed.oldest, {"portmap": 8.0})
        self.assertEqual(typed.max_by_parent, {"iptables<-portmap": 5})
        self.assertEqual(typed.last, {"portmap": 1})
        self.assertEqual(typed.peaks, [Peak(0.0, {"portmap": 5, "iptables": 5}), Peak(5.0, {"portmap": 1})])


class LockSummaries(unittest.TestCase):
    def test_holds_and_waiters(self) -> None:
        data = lines(
            {
                "t": 1.0,
                "holders": [{"pid": 10, "comm": "iptables", "cmd": "iptables -A X"}],
                "waiters": 2,
                "waiting": {"portmap": 2},
            },
            {"t": 3.0, "holders": [], "waiters": 0},
            {"t": 4.0, "holders": [{"pid": 11, "comm": "kube-proxy", "cmd": "iptables-restore"}], "waiters": 0},
            {"t": 4.5, "holders": [], "waiters": 0},
        )
        raw = summarize("xtables_lock", data)
        out = LockSummary.from_raw(raw)
        self.assertEqual(out.records, 4)
        self.assertEqual(out.window, Window(1.0, 4.5))
        self.assertEqual(out.held_seconds, 2.5)
        self.assertEqual(out.held_by_comm, {"iptables": 2.0, "kube-proxy": 0.5})
        self.assertEqual(out.waiting_seconds, 2.0)
        self.assertEqual(out.max_waiters, 2)
        self.assertEqual(out.max_waiters_by_comm, {"portmap": 2})
        self.assertEqual(out.longest_hold, LockHold("iptables", "iptables -A X", 2.0, 1.0))
        self.assertIs(out.raw, raw)


class PressureSummaries(unittest.TestCase):
    def test_maxima(self) -> None:
        raw = summarize("pressure", lines({"t": 1.0, "cpu_some_avg10": 1.5, "load1": 0.5}, {"t": 2.0, "load1": 2.0}))
        out = PressureSummary.from_raw(raw)
        self.assertEqual((out.records, out.window), (2, Window(1.0, 2.0)))
        self.assertEqual(out.max, {"cpu_some_avg10": 1.5, "load1": 2.0})


class KubeProxySummaries(unittest.TestCase):
    def test_syncs(self) -> None:
        data = lines(
            {"t": 1.0, "error": "unreachable"},
            {"t": 5.0, "syncs": 10, "sync_seconds": 1.0, "restore_failures": 0},
            {"t": 10.0, "syncs": 12, "sync_seconds": 2.0, "restore_failures": 1},
        )
        out = KubeProxySummary.from_raw(summarize("kube_proxy", data))
        self.assertEqual((out.records, out.window, out.unreachable_samples), (3, Window(1.0, 10.0), 1))
        self.assertEqual((out.first_reachable, out.syncs, out.sync_seconds), (5.0, 2, 1.0))
        self.assertEqual((out.max_mean_sync_seconds, out.restore_failures), (0.5, 1))
        self.assertEqual(out.last["syncs"], 12.0)

    def test_no_metrics(self) -> None:
        out = KubeProxySummary.from_raw(summarize("kube_proxy", lines({"t": 1.0, "error": "unreachable"})))
        self.assertEqual((out.records, out.unreachable_samples), (1, 1))
        self.assertIsNone(out.syncs)
        self.assertIsNone(out.first_reachable)
        self.assertEqual(out.last, {})


class AllSummaries(unittest.TestCase):
    def test_each_summary_has_records_and_window(self) -> None:
        for sampler in ("xtables_lock", "cni_exec", "pressure", "kube_proxy", "procs"):
            with self.subTest(sampler=sampler):
                out = summarize(sampler, lines({"t": 3.0}, {"t": 1.0}, {"t": 2.0, "error": "unreachable"}))
                self.assertEqual(out["records"], 3)
                self.assertEqual(out["window"], {"from": 1.0, "to": 3.0})
                empty = summarize(sampler, b"")
                self.assertEqual(empty["records"], 0)
                self.assertIsNone(empty["window"])

    def test_missing_data_gives_empty_summaries(self) -> None:
        out = Summaries.from_raw({})
        for s in (out.xtables_lock, out.cni_exec, out.procs, out.pressure, out.kube_proxy):
            with self.subTest(summary=type(s).__name__):
                self.assertEqual(s.records, 0)
                self.assertIsNone(s.window)
                self.assertEqual(s.raw, {})
        self.assertEqual((out.xtables_lock.max_waiters, out.xtables_lock.longest_hold), (0, None))
        self.assertEqual((out.cni_exec.by_program, out.cni_exec.longest), ({}, []))
        self.assertEqual(out.procs.peaks, [])
        self.assertIsNone(out.kube_proxy.syncs)

    def test_summaries_of_each_sampler(self) -> None:
        raw = {"pressure": summarize("pressure", lines({"t": 1.0, "load1": 1.0}))}
        out = Summaries.from_raw(raw)
        self.assertEqual(out.pressure.max, {"load1": 1.0})
        self.assertEqual(out.xtables_lock.records, 0)
        self.assertIs(out.raw, raw)


if __name__ == "__main__":
    unittest.main()
