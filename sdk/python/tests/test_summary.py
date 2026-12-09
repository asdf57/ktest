import json
import unittest

from ktest.engine.summary import summarize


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


if __name__ == "__main__":
    unittest.main()
