"""A fake engine for SDK tests: SDK calls go to plain Python functions instead of an engine."""

import unittest
from collections.abc import Callable
from typing import Any, override
from unittest import mock

from ktest import Json, Test

type Handler = Callable[..., Any]


class SDKTestCase(unittest.TestCase):
    """self.answer(method, value or fn(**params)) sets what an engine method returns; self.calls
    records every call. self.t is a Test talking to that fake engine. Unset methods return {}."""

    @override
    def setUp(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._answers: dict[str, Handler] = {}

        def direct(method: str, params: dict[str, Any]) -> dict[str, Any]:
            self.calls.append((method, dict(params)))
            handler = self._answers.get(method)
            return {"result": handler(**params) if handler else {}}

        patcher = mock.patch("ktest._rpc.direct", direct)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.t = Test(Json({"run_id": "r1", "run_label": "l1", "run_dir": "/tmp", "params": {}, "dry_run": False}))

    def answer(self, method: str, value: Any) -> None:
        self._answers[method] = value if callable(value) else (lambda **_: value)

    def methods(self) -> list[str]:
        return [m for m, _ in self.calls]
