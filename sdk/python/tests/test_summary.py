import json
import unittest

from ktest.observe.summary import summarize


def lines(*records: dict[str, object]) -> bytes:
    return "\n".join(json.dumps(r) for r in records).encode()


class ExecSummary(unittest.TestCase):

    def test_parents_and_peaks_by_program(self) -> None:
        data = lines(
            {"method": "proc_connector"},
            {
                "program": "portmap",
                "parent": "multus",
                "start": 0.0,
                "end": 5.0,
                "duration": 5.0
            },
            {
                "program": "portmap",
                "parent": "multus",
                "start": 1.0,
                "end": 6.0,
                "duration": 5.0
            },
            {
                "program": "iptables",
                "parent": "portmap",
                "start": 2.0,
                "end": 3.0,
                "duration": 1.0
            },
            {
                "program": "iptables",
                "parent": "kube-proxy",
                "start": 7.0,
                "end": 8.0,
                "duration": 1.0
            },
        )
        out = summarize("cni_exec", data)
        self.assertEqual(out["by_parent"], {"portmap<-multus": 2, "iptables<-portmap": 1, "iptables<-kube-proxy": 1})
        self.assertEqual(out["max_concurrent_by_program"], {"portmap": 2, "iptables": 1})
        self.assertEqual(out["max_concurrent"], 3)


class ProcsSummary(unittest.TestCase):

    def test_maxima_last_and_peaks(self) -> None:
        data = lines(
            {
                "t": 100.0,
                "count": {
                    "portmap": 2
                },
                "orphaned": {},
                "oldest": {
                    "portmap": 1.0
                },
                "by_parent": {}
            },
            {
                "t": 103.0,
                "count": {
                    "portmap": 5,
                    "iptables": 5
                },
                "orphaned": {
                    "portmap": 1
                },
                "oldest": {
                    "portmap": 4.0
                },
                "by_parent": {
                    "iptables<-portmap": 5
                }
            },
            {
                "t": 107.0,
                "count": {
                    "portmap": 1
                },
                "orphaned": {},
                "oldest": {
                    "portmap": 8.0
                },
                "by_parent": {}
            },
        )
        out = summarize("procs", data)
        self.assertEqual(out["max_count"], {"portmap": 5, "iptables": 5})
        self.assertEqual(out["max_orphaned"], {"portmap": 1})
        self.assertEqual(out["oldest"], {"portmap": 8.0})
        self.assertEqual(out["max_by_parent"], {"iptables<-portmap": 5})
        self.assertEqual(out["last"], {"portmap": 1})
        self.assertEqual(out["peaks"], [{
            "t": 0.0,
            "count": {
                "portmap": 5,
                "iptables": 5
            }
        }, {
            "t": 5.0,
            "count": {
                "portmap": 1
            }
        }])


if __name__ == "__main__":
    unittest.main()
