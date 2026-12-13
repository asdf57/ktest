"""A fake run for Test. The calls of Test and of its platform objects go to plain Python functions,
not to a run and an engine."""

import functools
import unittest
from collections.abc import Callable
from typing import Any, TypeAlias, override
from unittest import mock

from ktest_api import Json, _current
from ktest_api.engine.proc import background

from ktest import Test, _run

Handler: TypeAlias = Callable[..., Any]


class FakeEngine:
    """Gives the answer of each engine method by name: the answer that the test set, or {}. Records the calls."""

    def __init__(self) -> None:
        self.ctx = background()
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.answers: dict[str, Handler] = {}
        self.engine = self  # the platform calls go to the same fake

    def __getattr__(self, method: str) -> Handler:
        return functools.partial(self.handle, method)

    def handle(self, method: str, *args: Any, **params: Any) -> Any:
        """Record the call, and return the answer that the test set for the method, or {}."""
        if args:  # a function attribute of the engine (log) takes its value without a name
            params["args"] = list(args)
        self.calls.append((method, dict(params)))
        handler = self.answers.get(method)
        return handler(**params) if handler else {}


class SDKTestCase(unittest.TestCase):
    """self.answer(method, value or fn(**params)) sets the return value of an engine method. self.calls
    records each call. self.t is a Test that uses that fake engine."""

    @override
    def setUp(self) -> None:
        self.engine = FakeEngine()
        self.calls = self.engine.calls
        runs = mock.patch.object(_run._Current, "run", self.engine)  # pylint: disable=protected-access
        engines = mock.patch.object(_current._Current, "engine", self.engine)  # pylint: disable=protected-access
        for patcher in (runs, engines):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.t = Test(Json({"run_id": "r1", "scenario": "s", "run_dir": "/tmp", "params": {}}))

    def answer(self, method: str, value: Any) -> None:
        self.engine.answers[method] = value if callable(value) else (lambda **_: value)

    def methods(self) -> list[str]:
        return [m for m, _ in self.calls]
