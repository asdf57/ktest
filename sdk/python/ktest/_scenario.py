"""The @scenario decorator and typed params."""

import builtins
import inspect
from collections.abc import Callable
from typing import Any, Final, overload

MISSING: Final = object()

_TYPES: Final[dict[type, str]] = {int: "int", float: "float", bool: "bool", str: "str"}
_TYPE_NAMES: Final = {"int", "float", "bool", "str", "duration"}

type ParamType = type[int] | type[float] | type[bool] | type[str] | str


class Param:
    """A typed scenario parameter. `type` is int, float, bool, str or "duration"
    (a Go duration string like "10m", or seconds)."""

    def __init__(self, type: ParamType = "str", default: Any = MISSING, choices: list[Any] | None = None, doc: str = "") -> None:
        name = type
        if isinstance(type, builtins.type):
            name = _TYPES.get(type, "")
        if name not in _TYPE_NAMES:
            raise TypeError(f"param type must be one of int, float, bool, str, 'duration', not {type!r}")
        self.type: str = str(name)
        self.default = default
        self.choices = None
        if choices:
            self.choices = list(choices)
        self.doc = doc

    def describe(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": self.type, "has_default": self.default is not MISSING, "doc": self.doc}
        if self.default is not MISSING:
            out["default"] = self.default
        if self.choices:
            out["choices"] = self.choices
        return out


def param(type: ParamType = "str", default: Any = MISSING, choices: list[Any] | None = None, doc: str = "") -> Param:
    return Param(type, default, choices, doc)


def _as_param(value: Any) -> Param:
    """A plain default is shorthand for a param of its type: {"loops": 0}."""
    if isinstance(value, Param):
        return value
    for py_type in (bool, int, float, str):
        if isinstance(value, py_type):
            return Param(py_type, value)
    raise TypeError(f"param default {value!r} must be a Param or a bool/int/float/str")


class Scenario:
    def __init__(self, fn: Callable[..., Any], name: str, requires: list[str], params: dict[str, Any] | None,
                 recover: Callable[..., Any] | None = None) -> None:
        self.fn = fn
        self.recover = recover
        self.name = name
        self.doc = inspect.getdoc(fn) or ""
        self.requires = list(requires)
        self.params = {key: _as_param(value) for key, value in (params or {}).items()}
        accepted = inspect.signature(fn).parameters
        for key in self.params:
            if key not in accepted:
                raise TypeError(f"scenario {name}: param {key!r} is not an argument of the scenario function")

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "doc": self.doc,
            "requires": self.requires,
            "params": {key: p.describe() for key, p in self.params.items()},
        }


_registry: list[Scenario] = []


@overload
def scenario[F: Callable[..., Any]](fn: F, /) -> F: ...
@overload
def scenario[F: Callable[..., Any]](
    *, name: str | None = None, requires: list[str] | None = None, params: dict[str, Any] | None = None,
    recover: Callable[..., Any] | None = None,
) -> Callable[[F], F]: ...
def scenario[F: Callable[..., Any]](
    fn: F | None = None, /, *, name: str | None = None, requires: list[str] | None = None, params: dict[str, Any] | None = None,
    recover: Callable[..., Any] | None = None,
) -> F | Callable[[F], F]:
    """Mark the function that runs the test. It is called as fn(t, **params). `recover(t)`, if given,
    runs when the test failed or errored, after the collectors and before the site's health recipes and undo:
    for what only this test knows how to put right."""

    def wrap(f: F) -> F:
        _registry.append(Scenario(f, name or getattr(f, "__name__", "scenario"), requires or [], params, recover))
        return f

    if fn is not None:
        return wrap(fn)
    return wrap
