"""Evidence of t.check as JSON."""

import dataclasses
import threading
import unittest

from ktest._test import _as_json  # pylint: disable=protected-access  # the unit under test


@dataclasses.dataclass
class _Inner:
    name: str
    mtu: int


@dataclasses.dataclass
class _Outer:
    inner: _Inner
    items: list[_Inner]
    owner: object = dataclasses.field(default=None, repr=False)  # as node.platform: not evidence


class EvidenceTest(unittest.TestCase):
    def test_a_dataclass_without_its_hidden_fields(self) -> None:
        value = _Outer(_Inner("eth0", 1500), [_Inner("lo", 65536)], owner=threading.local())  # cannot be copied
        self.assertEqual(
            _as_json(value),
            {"inner": {"name": "eth0", "mtu": 1500}, "items": [{"name": "lo", "mtu": 65536}]},
        )


if __name__ == "__main__":
    unittest.main()
