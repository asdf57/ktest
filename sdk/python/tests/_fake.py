"""A fake engine for SDK tests: SDK calls go to plain Python functions instead of an engine."""

import unittest
from collections.abc import Callable
from typing import Any, TypeAlias, override
from unittest import mock

from ktest import Json, Test, _engine
from ktest.engine.proc import background

Handler: TypeAlias = Callable[..., Any]


class FakeEngine:
    """Answers each engine method by name: the answer that the test set, or {}. Records the calls."""

    def __init__(self) -> None:
        self.ctx = background()
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.answers: dict[str, Handler] = {}
        self.platform = self  # the platform calls go to the same fake

    def __getattr__(self, method: str) -> Handler:

        def handle(**params: Any) -> Any:
            self.calls.append((method, dict(params)))
            handler = self.answers.get(method)
            return handler(**params) if handler else {}

        return handle


class SDKTestCase(unittest.TestCase):
    """self.answer(method, value or fn(**params)) sets what an engine method returns; self.calls
    records every call. self.t is a Test talking to that fake engine."""

    @override
    def setUp(self) -> None:
        self.engine = FakeEngine()
        self.calls = self.engine.calls
        patcher = mock.patch.object(_engine._Current, "run", self.engine)  # pylint: disable=protected-access
        patcher.start()
        self.addCleanup(patcher.stop)
        self.t = Test(Json({"run_id": "r1", "run_label": "l1", "run_dir": "/tmp", "params": {}}))

    def answer(self, method: str, value: Any) -> None:
        self.engine.answers[method] = value if callable(value) else (lambda **_: value)

    def methods(self) -> list[str]:
        return [m for m, _ in self.calls]
